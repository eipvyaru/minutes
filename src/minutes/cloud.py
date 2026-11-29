"""Durable Yandex imports and an independently scheduled scanner."""

from contextlib import closing
import hashlib
from pathlib import Path
import random
import re
import shutil
import sqlite3
import time
from urllib.parse import urljoin
from uuid import uuid4

from fastapi import APIRouter, HTTPException
import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .scanner import ScannerLedger
from .yandex import YandexDisk


API = "https://cloud-api.yandex.net"
LIMIT = 2_000_000_000
SUPPORTED_EXTENSIONS = {".mp3", ".m4a", ".mp4a", ".mp4", ".webm"}
DOWNLOAD_SECONDS = 720


class CloudError(ValueError):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


def _cloud_error(error: Exception) -> CloudError:
    if isinstance(error, CloudError):
        return error
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in {401, 403}:
            return CloudError(status, "access_denied", "Доступ к файлу или Яндекс Диску запрещён.")
        if status == 404:
            return CloudError(404, "not_found", "На Яндекс Диске файл не найден.")
        if status == 429:
            return CloudError(429, "rate_limited", "Яндекс Диск временно ограничил запросы.")
    if isinstance(error, httpx.HTTPError):
        return CloudError(503, "unavailable", "Яндекс Диск временно недоступен.")
    return CloudError(422, "invalid_source", "Некорректная ссылка или сведения о файле.")


def _file(raw: dict) -> dict:
    name, size = raw.get("name"), raw.get("size")
    if (raw.get("type") != "file" or not isinstance(name, str)
            or "/" in name or "\\" in name or len(name) > 255 or any(ord(char) < 32 for char in name)
            or Path(name).suffix.lower() not in SUPPORTED_EXTENSIONS):
        raise CloudError(422, "invalid_file", "Выберите аудио или видео поддерживаемого формата.")
    if type(size) is not int or not 0 < size <= LIMIT:
        raise CloudError(413 if type(size) is int and size > LIMIT else 422,
                         "invalid_size", "Поддерживаются непустые файлы до 2 ГБ.")
    checksum = {
        key: value.lower() for key, length in (("sha256", 64), ("md5", 32))
        if isinstance(value := raw.get(key), str) and re.fullmatch(r"[a-fA-F0-9]+", value)
        and len(value) == length
    }
    resource = raw.get("resource_id")
    identity = "id:" + resource if isinstance(resource, str) and resource else "path:" + raw.get("path", name)
    return {
        "name": name, "size": size, "resource_id": hashlib.sha256(identity.encode()).hexdigest(),
        "modified": raw.get("modified"), **checksum,
    }


class CloudService:
    def __init__(self, database: Path, token: str, period: int = 10):
        if not 1 <= period <= 3600:
            raise ValueError("invalid scan interval")
        self.database = database
        self.token = token
        self.period = period
        self.ledger = ScannerLedger(database)

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _api(self):
        return httpx.Client(base_url=API, timeout=20, trust_env=False, follow_redirects=False)

    def _transfer_client(self):
        return httpx.Client(timeout=30, trust_env=False, follow_redirects=False)

    def initialize(self):
        self.ledger.initialize()
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cloud_imports (
                    recording TEXT PRIMARY KEY, kind TEXT NOT NULL, locator TEXT NOT NULL,
                    account TEXT, resource TEXT NOT NULL, size INTEGER NOT NULL,
                    sha256 TEXT, md5 TEXT
                );
                CREATE TABLE IF NOT EXISTS cloud_scan (
                    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL,
                    generation INTEGER NOT NULL, next_at REAL NOT NULL,
                    last_at REAL, actual_interval REAL, failures INTEGER NOT NULL,
                    error TEXT, suspended INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO cloud_scan VALUES (1,0,0,0,NULL,NULL,0,NULL,0);
            """)

    def _snapshot(self, disk: YandexDisk):
        items = []
        for raw in disk.files():
            try:
                item = _file(raw)
            except CloudError:
                continue
            items.append({**item, "path": raw["path"]})
        return items

    def list_files(self):
        with self._api() as client:
            return [
                {key: item[key] for key in ("name", "size", "resource_id")}
                for item in self._snapshot(YandexDisk(client, self.token))
            ]

    @staticmethod
    def _enqueue(db, kind, locator, item, account=None, analysis_scope="INTERACTIVE"):
        identifier = uuid4().hex
        now = time.time()
        db.execute("""
            INSERT INTO recordings(id,filename,created,expires,status,analysis_scope) VALUES(?,?,?,?,?,?)
        """, (identifier, item["name"], now, now + 48 * 3600, "RECEIVING", analysis_scope))
        db.execute("""
            INSERT INTO cloud_imports VALUES (?,?,?,?,?,?,?,?)
        """, (
            identifier, kind, locator, account, item["resource_id"], item["size"],
            item.get("sha256"), item.get("md5"),
        ))
        db.execute("INSERT INTO jobs(job_key,stage) VALUES (?,?)", (identifier + ":initial", "cloud"))
        return identifier

    def import_public(self, link: str):
        with self._api() as client:
            disk = YandexDisk(client, self.token)
            item = self._public_file(disk, link)
            disk.public_download(link)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.ledger.mark_handled(db, "public", item)
            return self._enqueue(db, "public", link, item)

    @staticmethod
    def _public_file(disk, link):
        raw = disk.public_resource(link)
        raw["path"] = raw.get("public_key") or link
        return _file(raw)

    def import_private(self, resource: str):
        with self._api() as client:
            disk = YandexDisk(client, self.token)
            account = disk.account()
            item = next((item for item in self._snapshot(disk) if item["resource_id"] == resource), None)
        if item is None:
            raise CloudError(404, "not_found", "Файл отсутствует в папке Minutes AI.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.ledger.mark_handled(db, account, item)
            return self._enqueue(db, "private", item["path"], item, account)

    def scan_state(self):
        with closing(self._connect()) as db:
            state = db.execute("SELECT * FROM cloud_scan WHERE id=1").fetchone()
        return {
            "enabled": bool(state["enabled"]), "suspended": bool(state["suspended"]),
            "nominal_interval": self.period, "actual_interval": state["actual_interval"],
            "next_scan_at": state["next_at"] if state["enabled"] and not state["suspended"] else None,
            "error": state["error"],
        }

    def set_scan(self, enabled: bool):
        with closing(self._connect()) as db, db:
            db.execute("""
                UPDATE cloud_scan SET enabled=?, generation=generation+1, next_at=0,
                    suspended=0, failures=0, error=NULL WHERE id=1
            """, (enabled,))
        return self.scan_state()

    def tick_scanner(self, *, now: float | None = None):
        now = time.time() if now is None else now
        with closing(self._connect()) as db:
            state = db.execute("SELECT * FROM cloud_scan WHERE id=1").fetchone()
        if not state["enabled"] or state["suspended"] or state["next_at"] > now:
            return
        generation = state["generation"]
        try:
            with self._api() as client:
                disk = YandexDisk(client, self.token)
                account, items = disk.account(), self._snapshot(disk)
        except (ValueError, KeyError, httpx.HTTPError) as error:
            public = _cloud_error(error)
            failures = state["failures"] + 1
            delay = min(600, self.period * 2 ** min(6, failures) + random.uniform(0, self.period))
            if isinstance(error, httpx.HTTPStatusError):
                retry_after = error.response.headers.get("Retry-After", "")
                if retry_after.isdigit() and len(retry_after) <= 8:
                    delay = max(delay, int(retry_after))
            with closing(self._connect()) as db, db:
                db.execute("""
                    UPDATE cloud_scan SET next_at=?, last_at=?, actual_interval=?,
                        failures=?, error=?, suspended=? WHERE generation=?
                """, (
                    now + delay, now, now - state["last_at"] if state["last_at"] is not None else None,
                    failures, str(public), int(public.status in {401, 403}), generation,
                ))
            return

        def schedule(db):
            return db.execute("""
                UPDATE cloud_scan SET next_at=?, last_at=?, actual_interval=?, failures=0, error=NULL
                WHERE id=1 AND enabled=1 AND generation=? AND next_at<=?
            """, (now + self.period, now, now - state["last_at"] if state["last_at"] is not None else None,
                  generation, now)).rowcount == 1

        self.ledger.observe(
            account, items,
            lambda db, item: self._enqueue(db, "private", item["path"], item, account,
                                           analysis_scope="INTERACTIVE"),
            guard=schedule,
        )

    def run_scanner(self, stop):
        while not stop.is_set():
            try:
                self.tick_scanner()
            except (OSError, sqlite3.Error, ValueError):
                with closing(self._connect()) as db, db:
                    db.execute(
                        "UPDATE cloud_scan SET next_at=?, error=? WHERE enabled=1",
                        (time.time() + self.period, "Сканирование временно недоступно."),
                    )
            stop.wait(1)

    def _receiving(self, identifier):
        with closing(self._connect()) as db:
            return db.execute("""
                SELECT cloud_imports.* FROM cloud_imports JOIN recordings ON id=recording
                WHERE recording=? AND deleted=0
            """, (identifier,)).fetchone()

    def receive(self, identifier: str, directory: Path) -> float:
        info = self._receiving(identifier)
        if info is None:
            raise CloudError(410, "deleted", "Импорт отменён.")
        directory.mkdir(parents=True, exist_ok=True)
        source, partial = directory / "source", directory / "source.cloud.part"
        if source.is_file() and source.stat().st_size == info["size"]:
            if not any(info[key] for key in ("sha256", "md5")):
                return source.stat().st_mtime
            if self._matches_hashes(source, info):
                return source.stat().st_mtime
            source.unlink(missing_ok=True)
        try:
            with self._api() as client:
                disk = YandexDisk(client, self.token)
                if info["kind"] == "private":
                    if disk.account() != info["account"]:
                        raise CloudError(403, "account_changed", "Изменился аккаунт Яндекс Диска.")
                    item = _file(disk.private_resource(info["locator"]))
                    href = disk.private_download(info["locator"])
                else:
                    item = self._public_file(disk, info["locator"])
                    href = disk.public_download(info["locator"])
            if any(info[key] and item.get("resource_id" if key == "resource" else key) != info[key]
                   for key in ("resource", "size", "sha256", "md5")):
                raise CloudError(409, "source_changed", "Файл изменился после постановки в очередь.")
            self._download(identifier, href, partial, info)
            partial.replace(source)
            return source.stat().st_mtime
        except CloudError as error:
            if error.code in {"source_changed", "size_changed"}:
                partial.unlink(missing_ok=True)
            raise
        except httpx.HTTPError as error:
            # Keep the durable partial on transport interruption. The next worker
            # attempt validates and resumes it with an HTTP Range request.
            raise _cloud_error(error) from None
        except (ValueError, KeyError) as error:
            partial.unlink(missing_ok=True)
            raise _cloud_error(error) from None

    def _download(self, identifier, href, partial, info):
        expected = info["size"]
        reserve = 256 * 1024 * 1024
        hashes = {key: hashlib.new(key, usedforsecurity=False) for key in ("sha256", "md5") if info[key]}
        offset = partial.stat().st_size if partial.is_file() else 0
        if offset > expected:
            partial.unlink(missing_ok=True)
            offset = 0
        if offset == expected:
            if hashes and self._matches_hashes(partial, info):
                self._check_transfer(identifier, partial, expected, expected, reserve)
                return
            partial.unlink(missing_ok=True)
            offset = 0
            hashes = {key: hashlib.new(key, usedforsecurity=False) for key in hashes}
        elif offset and hashes:
            with partial.open("rb") as existing:
                for block in iter(lambda: existing.read(1024 * 1024), b""):
                    for digest in hashes.values():
                        digest.update(block)
        elif offset:
            # Without a trusted provider checksum, a partial cannot be bound to
            # the current resource version. Restart rather than splice editions.
            partial.unlink(missing_ok=True)
            offset = 0
        if shutil.disk_usage(partial.parent).free < expected - offset + reserve:
            raise CloudError(507, "low_disk", "Недостаточно места для загрузки.")
        last_check = -1.0
        start = time.monotonic()
        with self._transfer_client() as client:
            for hop in range(5):
                headers = {"Accept-Encoding": "identity"}
                if offset:
                    headers["Range"] = f"bytes={offset}-"
                if hop == 0 and info["kind"] == "private" and YandexDisk.download_accepts_oauth(href):
                    headers["Authorization"] = f"OAuth {self.token}"
                with client.stream("GET", href, headers=headers) as response:
                    if response.is_redirect:
                        href = YandexDisk._download_url({"href": urljoin(href, response.headers["Location"])})
                        continue
                    if offset and response.status_code == 416:
                        partial.unlink(missing_ok=True)
                        offset = 0
                        hashes = {key: hashlib.new(key, usedforsecurity=False) for key in hashes}
                        continue
                    response.raise_for_status()
                    if offset and response.status_code == 200:
                        # Some Yandex download endpoints ignore Range. Restart safely
                        # from byte zero instead of appending a full response.
                        offset = 0
                        hashes = {key: hashlib.new(key, usedforsecurity=False) for key in hashes}
                    elif offset and response.status_code == 206:
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",
                                             response.headers.get("Content-Range", ""))
                        if (not match or int(match.group(1)) != offset
                                or int(match.group(2)) != expected - 1
                                or int(match.group(3)) != expected):
                            # No bytes were appended. Discard the untrusted prefix
                            # and retry from byte zero.
                            partial.unlink(missing_ok=True)
                            offset = 0
                            hashes = {key: hashlib.new(key, usedforsecurity=False) for key in hashes}
                            continue
                    elif response.status_code != 200:
                        raise CloudError(422, "invalid_download", "Яндекс Диск не вернул полный файл.")
                    length = response.headers.get("Content-Length")
                    expected_length = expected - offset
                    if length is not None and (not length.isdigit() or int(length) != expected_length):
                        raise CloudError(409, "size_changed", "Размер файла на Яндекс Диске изменился.")
                    total = offset
                    with partial.open("ab" if offset else "wb") as output:
                        for block in response.iter_raw(chunk_size=256 * 1024):
                            now = time.monotonic()
                            if now - start > DOWNLOAD_SECONDS:
                                raise CloudError(503, "download_timeout", "Истекло время ожидания файла.")
                            if now - last_check >= 1:
                                self._check_transfer(identifier, partial, total, expected, reserve)
                                last_check = now
                            total += len(block)
                            if total > expected:
                                raise CloudError(409, "size_changed", "Размер файла на Яндекс Диске изменился.")
                            for digest in hashes.values():
                                digest.update(block)
                            output.write(block)
                    if total != expected or any(digest.hexdigest() != info[key] for key, digest in hashes.items()):
                        raise CloudError(409, "source_changed", "Не совпали размер или контрольная сумма файла.")
                    self._check_transfer(identifier, partial, total, expected, reserve)
                    return
        raise CloudError(422, "too_many_redirects", "Яндекс Диск не вернул прямую ссылку.")

    def _check_transfer(self, identifier, partial, total, expected, reserve):
        if self._receiving(identifier) is None:
            raise CloudError(410, "deleted", "Импорт отменён.")
        if shutil.disk_usage(partial.parent).free < expected - total + reserve:
            raise CloudError(507, "low_disk", "Недостаточно места для загрузки.")

    @staticmethod
    def _matches_hashes(path, info):
        hashes = {key: hashlib.new(key, usedforsecurity=False) for key in ("sha256", "md5") if info[key]}
        if not hashes:
            return False
        with path.open("rb") as existing:
            for block in iter(lambda: existing.read(1024 * 1024), b""):
                for digest in hashes.values():
                    digest.update(block)
        return all(digest.hexdigest() == info[key] for key, digest in hashes.items())

    @staticmethod
    def received(db, identifier: str, received_at: float):
        db.execute("""
            UPDATE recordings SET created=?, expires=?, status='RECEIVED', error=NULL
            WHERE id=? AND deleted=0
        """, (received_at, received_at + 48 * 3600, identifier))
        db.execute("DELETE FROM cloud_imports WHERE recording=?", (identifier,))


class _ImportPublic(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(max_length=2048)


class _ImportPrivate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource_id: str = Field(pattern=r"^[0-9a-f]{64}$")


class _ScanToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


def cloud_router(service: CloudService):
    router = APIRouter(prefix="/api/v1")

    def call(operation):
        try:
            return operation()
        except (httpx.HTTPError, ValueError, KeyError) as error:
            public = _cloud_error(error)
            raise HTTPException(public.status, {"code": public.code, "message": str(public)}) from None

    @router.get("/yadisk/files")
    def files():
        return {"files": call(service.list_files)}

    @router.post("/recordings/import/public", status_code=202)
    def public_source(body: _ImportPublic):
        return {"id": call(lambda: service.import_public(body.url))}

    @router.post("/recordings/import/yadisk", status_code=202)
    def private_source(body: _ImportPrivate):
        return {"id": call(lambda: service.import_private(body.resource_id))}

    @router.get("/scanner")
    def scan_state():
        return service.scan_state()

    @router.put("/scanner")
    def scan_toggle(body: _ScanToggle):
        return service.set_scan(body.enabled)

    return router
