"""One-worker durable media spool with owner and retention checks."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
from shutil import disk_usage, rmtree
from threading import Event, RLock
import time
from uuid import uuid4

from .processing import MediaError, OUTPUT_BYTES, ProcessingStopped, Tools, process_media

RETENTION_SECONDS = 48 * 60 * 60
DISK_RESERVE = 256 * 1024 * 1024 + 3 * OUTPUT_BYTES
JOB_ID = re.compile(r"[a-f0-9]{32}")
logger = logging.getLogger("media.store")


class MediaStore:
    def __init__(self, root: Path, tools: Tools):
        self.root = root
        self.tools = tools
        self.lock = RLock()
        self.records: dict[str, dict] = {}
        self.cancelled_keys: dict[tuple[str, str], float] = {}
        self.active: str | None = None
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in self.root.iterdir():
            if (path.name.startswith("cancelled-") and path.suffix == ".json"
                    and not path.is_symlink() and path.is_file()):
                try:
                    marker = json.loads(path.read_text(encoding="utf-8"))
                    identity = (marker["owner"], marker["key"])
                    if marker["expires_at"] > time.time():
                        self.cancelled_keys[identity] = marker["expires_at"]
                    else:
                        path.unlink(missing_ok=True)
                except (OSError, KeyError, TypeError, json.JSONDecodeError):
                    path.unlink(missing_ok=True)
                continue
            if not JOB_ID.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
                continue
            state = path / "state.json"
            if not state.is_file():
                rmtree(path)
                continue
            record = json.loads(state.read_text(encoding="utf-8"))
            if record["status"] == "processing":
                for temporary in path.glob("*.wav"):
                    temporary.unlink()
                record["status"] = "queued"
                self._save(path.name, record)
            elif record["status"] == "ready":
                (path / "source.media").unlink(missing_ok=True)
            self.records[path.name] = record
        self.expire()

    def _save(self, job_id: str, record: dict) -> None:
        directory = self.root / job_id
        temporary = directory / "state.tmp"
        temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        temporary.replace(directory / "state.json")

    def _save_cancelled_key(self, owner: str, key: str, expires_at: float) -> None:
        digest = sha256((owner + "\0" + key).encode("utf-8")).hexdigest()
        marker = self.root / f"cancelled-{digest}.json"
        temporary = marker.with_suffix(".tmp")
        temporary.write_text(json.dumps({"owner": owner, "key": key, "expires_at": expires_at}),
                             encoding="utf-8")
        temporary.replace(marker)

    def _cancelled(self, owner: str, key: str) -> bool:
        expires_at = self.cancelled_keys.get((owner, key))
        if expires_at is None:
            return False
        if expires_at > time.time():
            return True
        self.cancelled_keys.pop((owner, key), None)
        digest = sha256((owner + "\0" + key).encode("utf-8")).hexdigest()
        (self.root / f"cancelled-{digest}.json").unlink(missing_ok=True)
        return False

    def ensure_key_active(self, owner: str, key: str) -> None:
        with self.lock:
            if self._cancelled(owner, key):
                raise MediaError("expired", "Задание обработки удалено.")

    def existing(self, owner: str, key: str) -> str | None:
        with self.lock:
            for job_id, record in self.records.items():
                if record["owner"] == owner and record["key"] == key:
                    self._check(owner, job_id)
                    return job_id
        return None

    def new_upload(self, owner: str, content_length: int = 0) -> tuple[str, Path]:
        with self.lock:
            self.check_disk(content_length)
            job_id = uuid4().hex
            directory = self.root / job_id
            directory.mkdir(mode=0o700)
            return job_id, directory / "source.media"

    def check_disk(self, remaining: int = 0) -> None:
        if disk_usage(self.root).free < DISK_RESERVE + remaining:
            raise MediaError("low_disk", "Недостаточно свободного места для обработки медиа.")

    def submit(self, job_id: str, owner: str, key: str, received: float, expires: float) -> None:
        with self.lock:
            if self._cancelled(owner, key):
                raise MediaError("expired", "Задание обработки удалено.")
            record = {
                "owner": owner, "key": key, "received_at": received, "expires_at": expires,
                "status": "queued", "metadata": None, "segments": [], "error": None,
            }
            if self._expired(record):
                raise MediaError("expired", "Срок хранения файла истёк.")
            self._save(job_id, record)
            self.records[job_id] = record

    def discard_upload(self, job_id: str) -> None:
        with self.lock:
            if job_id not in self.records:
                rmtree(self.root / job_id)

    @staticmethod
    def _expired(record: dict) -> bool:
        return record["expires_at"] <= time.time() + 1

    def _check(self, owner: str, job_id: str) -> dict:
        record = self.records.get(job_id)
        if record is None or record["owner"] != owner:
            raise MediaError("not_found", "Задание обработки не найдено.")
        if self._expired(record) or record["status"] == "deleted":
            raise MediaError("expired", "Файлы задания удалены или срок хранения истёк.")
        return record

    def status(self, owner: str, job_id: str) -> dict:
        with self.lock:
            record = self._check(owner, job_id)
            return {"job_id": job_id, **{
                key: record[key] for key in ("status", "metadata", "segments", "error")
            }}

    def segment(self, owner: str, job_id: str, index: int) -> bytes:
        with self.lock:
            record = self._check(owner, job_id)
            if record["status"] != "ready" or not 0 <= index < len(record["segments"]):
                raise MediaError("not_found", "Аудиофрагмент не найден.")
            return (self.root / job_id / f"{index}.wav").read_bytes()

    def request_delete(self, owner: str, job_id: str) -> bool:
        with self.lock:
            record = self.records.get(job_id)
            if record is None or record["owner"] != owner:
                raise MediaError("not_found", "Задание обработки не найдено.")
            self._delete(job_id, record)
            return self.active == job_id

    def request_delete_by_key(self, owner: str, key: str) -> tuple[str | None, bool]:
        """Delete an idempotent job even when its submit response was lost."""
        with self.lock:
            marker_expires = time.time() + RETENTION_SECONDS + 3 * 60 * 60
            self.cancelled_keys[(owner, key)] = marker_expires
            self._save_cancelled_key(owner, key, marker_expires)
            for job_id, record in self.records.items():
                if record["owner"] == owner and record["key"] == key:
                    if record["status"] != "deleted":
                        self._delete(job_id, record)
                    return job_id, self.active == job_id
            return None, False

    def deletion_pending(self, job_id: str) -> bool:
        with self.lock:
            return self.active == job_id

    def _delete(self, job_id: str, record: dict) -> None:
        record.update(status="deleted", metadata=None, segments=[], error=None)
        self._save(job_id, record)
        if self.active != job_id:
            self._purge_media(job_id)

    def _purge_media(self, job_id: str) -> None:
        directory = self.root / job_id
        (directory / "source.media").unlink(missing_ok=True)
        for path in directory.glob("*.wav"):
            path.unlink()

    def expire(self) -> None:
        with self.lock:
            now = time.time()
            for owner, key in list(self.cancelled_keys):
                if self.cancelled_keys[(owner, key)] <= now:
                    self.cancelled_keys.pop((owner, key), None)
                    digest = sha256((owner + "\0" + key).encode("utf-8")).hexdigest()
                    (self.root / f"cancelled-{digest}.json").unlink(missing_ok=True)
            for job_id, record in list(self.records.items()):
                if self._expired(record):
                    if self.active == job_id:
                        if record["status"] != "deleted":
                            self._delete(job_id, record)
                    else:
                        rmtree(self.root / job_id)
                        del self.records[job_id]
                elif record["status"] in {"deleted", "failed"} and self.active != job_id:
                    self._purge_media(job_id)

    def _claim(self) -> tuple[str, dict] | None:
        with self.lock:
            if self.active is not None:
                return None
            for job_id, record in sorted(self.records.items(), key=lambda pair: pair[1]["received_at"]):
                if record["status"] == "queued" and not self._expired(record):
                    record["status"] = "processing"
                    self._save(job_id, record)
                    self.active = job_id
                    return job_id, record
        return None

    def process_next(self, shutdown: Event, process: Callable = process_media) -> bool:
        self.expire()
        job = self._claim()
        if job is None:
            return False
        job_id, record = job
        directory = self.root / job_id
        logger.info("media_processing_started", extra={"event": "media.processing_started",
                    "recording_id": record.get("key"), "job_key": job_id, "stage": "media"})

        def stopped() -> bool:
            with self.lock:
                return shutdown.is_set() or record["status"] == "deleted" or self._expired(record)

        error = None
        try:
            metadata, segments = process(directory / "source.media", directory, self.tools, stopped)
        except ProcessingStopped:
            error = {"code": "media_interrupted", "message": "Обработка медиа была прервана."}
            logger.info("media_processing_interrupted", extra={"event": "media.processing_interrupted",
                        "recording_id": record.get("key"), "job_key": job_id, "stage": "media"})
        except MediaError as exc:
            error = {"code": exc.code, "message": str(exc)}
            logger.exception("media_processing_failed", extra={"event": "media.processing_failed",
                              "recording_id": record.get("key"), "job_key": job_id,
                              "stage": "media", "error_type": type(exc).__name__})
        except (OSError, ValueError):
            error = {"code": "media_error", "message": "Ошибка хранения или обработки медиа."}
            logger.exception("media_processing_failed", extra={"event": "media.processing_failed",
                              "recording_id": record.get("key"), "job_key": job_id,
                              "stage": "media", "error_type": "processing_error"})
        finally:
            with self.lock:
                self.active = None
                if record["status"] == "deleted" or self._expired(record):
                    self._delete(job_id, record)
                elif shutdown.is_set():
                    for path in directory.glob("*.wav"):
                        path.unlink()
                    record["status"] = "queued"
                    self._save(job_id, record)
                elif error is not None:
                    record.update(status="failed", error=error)
                    self._save(job_id, record)
                    self._purge_media(job_id)
                else:
                    record.update(status="ready", metadata=metadata, segments=segments)
                    self._save(job_id, record)
                    logger.info("media_processing_completed", extra={"event": "media.processing_completed",
                                "recording_id": record.get("key"), "job_key": job_id,
                                "stage": "media", "segment_count": len(segments)})
                if error is not None and record["status"] == "failed":
                    logger.error("media_job_failed", extra={"event": "media.job_failed",
                                 "recording_id": record.get("key"), "job_key": job_id,
                                 "stage": "media", "error_type": error["code"]})
                    (directory / "source.media").unlink(missing_ok=True)
        return True
