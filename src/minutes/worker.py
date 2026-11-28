"""Single worker with recoverable media and ASR checkpoints."""

from contextlib import closing
import os
import shutil
import sqlite3
import time
from threading import Event, Thread
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from minutes.asr import ASRClient
from minutes.jobs import JobQueue
from minutes.budget import Authorization, BudgetLedger, BudgetDenied
from minutes.analysis import analyze
from minutes.minutes_document import render_minutes
from minutes.recordings import Recordings
from minutes.settings import Settings
from minutes.transcripts import Transcripts
from minutes.cloud import CloudService
from minutes.cloud import CloudError


def expire_sources(settings, records, stop):
    """Delete source copies independently of long Media, ASR and LLM requests."""
    with httpx.Client(base_url=settings.media_url, timeout=15,
                      headers={"X-Media-Token": settings.media_token}) as media:
        while not stop.is_set():
            try:
                for row in records.list():
                    if row["expires"] > time.time() + 60:
                        continue
                    directory = settings.data / row["id"]
                    for name in ("source", "source.part", "source.cloud.part", "segment.wav"):
                        (directory / name).unlink(missing_ok=True)
                    if row["media_job"]:
                        try:
                            media.delete("/v1/media/jobs/" + row["media_job"])
                        except httpx.HTTPError:
                            pass
            except (OSError, sqlite3.Error):
                pass
            stop.wait(10)


def run():
    settings = Settings.from_environment()
    settings.data.mkdir(parents=True, exist_ok=True)
    database = settings.data / "minutes.db"
    queue = JobQueue(database)
    records = Recordings(database)
    transcripts = Transcripts(database)
    cloud = CloudService(database, os.environ.get("YANDEX_DISK_OAUTH_TOKEN", ""))
    ledger = BudgetLedger(database)
    for store in (queue, records, transcripts):
        store.initialize()
    ledger.initialize()
    cloud.initialize()
    Thread(target=cloud.run_scanner, args=(Event(),), daemon=True).start()
    Thread(target=expire_sources, args=(settings, records, Event()), daemon=True).start()
    auth = ledger.get_authorization("INTERACTIVE")
    if auth is None and os.environ.get("LLM_PAID_ENABLED") == "true":
        start = time.time()
        auth = Authorization("DZ07-R1-INTERACTIVE-20261127", "INTERACTIVE", start,
                             start + 30 * 86400, 10_000, 24, 6, 10)
        ledger.authorize(auth)
    with httpx.Client(base_url=settings.media_url, timeout=180,
                      headers={"X-Media-Token": settings.media_token}) as media, \
            httpx.Client(base_url=settings.asr_url, timeout=600) as asr_http, \
            httpx.Client(base_url=os.environ.get("LLM_BASE_URL", "https://api.kodikrouter.ru/v1"),
                         timeout=120, headers={"Authorization": "Bearer " + os.environ.get("LLM_API_KEY", "")}) as llm:
        asr = ASRClient(asr_http, settings.asr_token)
        while True:
            try:
                with closing(records.connect()) as db:
                    cleanup = db.execute("SELECT * FROM cleanup_jobs").fetchall()
                rows = records.list()
            except sqlite3.Error:
                time.sleep(3)
                continue
            for item in cleanup:
                try:
                    if item["media_job"]:
                        response = media.delete("/v1/media/jobs/" + item["media_job"])
                        if response.status_code not in {204, 404, 410}:
                            continue
                    directory = settings.data / item["recording"]
                    if directory.exists():
                        shutil.rmtree(directory)
                    with closing(records.connect()) as db, db:
                        db.execute("DELETE FROM cleanup_jobs WHERE recording=?", (item["recording"],))
                except (OSError, sqlite3.Error, httpx.HTTPError):
                    continue
            for row in rows:
                if row["expires"] <= time.time():
                    source = settings.data / row["id"] / "source"
                    source.unlink(missing_ok=True)
                    (settings.data / row["id"] / "segment.wav").unlink(missing_ok=True)
                    (settings.data / row["id"] / "source.cloud.part").unlink(missing_ok=True)
                    (settings.data / row["id"] / "source.part").unlink(missing_ok=True)
                    if row["media_job"]:
                        try:
                            media.delete("/v1/media/jobs/" + row["media_job"]).raise_for_status()
                        except httpx.HTTPError:
                            continue
            for row in rows:
                try:
                    if row["status"] == "RECEIVING" and (settings.data / row["id"] / "source").exists():
                        records.mark_received(row["id"])
                    if row["status"] == "RECEIVED" and (settings.data / row["id"] / "source").exists():
                        queue.enqueue(row["id"] + ":initial", "media")
                    if row["status"] == "RECEIVING" and row["expires"] <= time.time():
                        (settings.data / row["id"] / "source.part").unlink(missing_ok=True)
                except (OSError, sqlite3.Error):
                    continue
            try:
                job = queue.claim(lease_seconds=900)
            except sqlite3.Error:
                time.sleep(3)
                continue
            if job is None:
                time.sleep(1)
                continue
            identifier = job.key.split(":", 1)[0]
            reanalysis = ":reanalysis:" in job.key
            try:
                row = records.get(identifier)
            except sqlite3.Error:
                time.sleep(3)
                continue
            if row is None:
                queue.cancel(job.key)
                continue
            directory = settings.data / identifier
            try:
                if job.stage == "cloud":
                    received_at = cloud.receive(identifier, directory)
                    queue.checkpoint(job, "media", write=lambda db: cloud.received(db, identifier, received_at))
                elif job.stage == "media":
                    if row["expires"] <= time.time():
                        raise ValueError("Истёк срок хранения исходного файла")
                    with (directory / "source").open("rb") as source:
                        response = media.post("/v1/media/jobs",
                            headers={"Idempotency-Key": identifier},
                            data={"profile": "asr", "expires_at": str(row["expires"])},
                            files={"file": (row["filename"], source, "application/octet-stream")})
                    response.raise_for_status()
                    media_job = response.json()["job_id"]
                    saved = queue.checkpoint(job, "wait-media", write=lambda db: db.execute(
                        "UPDATE recordings SET media_job=?,status='SEGMENTING' WHERE id=? AND deleted=0",
                        (media_job, identifier)))
                    if not saved:
                        media.delete("/v1/media/jobs/" + media_job)
                elif job.stage == "wait-media":
                    response = media.get("/v1/media/jobs/" + row["media_job"])
                    response.raise_for_status()
                    result = response.json()
                    if result["status"] in {"queued", "processing"}:
                        time.sleep(1)
                        queue.checkpoint(job, "wait-media")
                    elif result["status"] == "ready":
                        count = len(result["segments"])
                        if count == 0:
                            raise ValueError("Речь не обнаружена")
                        metadata = result.get("metadata") or {}
                        queue.checkpoint(job, "asr-0", write=lambda db: db.execute(
                            "UPDATE recordings SET segment_count=?,status='TRANSCRIBING',duration_seconds=?,has_video=? WHERE id=? AND deleted=0",
                            (count, (int(metadata.get("duration_ms", 0)) + 999) // 1000,
                             int(bool(metadata.get("has_video"))), identifier)))
                    else:
                        raise ValueError("Не удалось обработать медиа")
                elif job.stage.startswith("asr-"):
                    if row["expires"] <= time.time():
                        raise ValueError("Истёк срок хранения исходного файла")
                    index = int(job.stage[4:])
                    response = media.get(f"/v1/media/jobs/{row['media_job']}/segments/{index}")
                    response.raise_for_status()
                    segment = directory / "segment.wav"
                    segment.write_bytes(response.content)
                    try:
                        text = asr.transcribe(segment, f"{identifier}-{index}")
                    finally:
                        segment.unlink(missing_ok=True)
                    if row["expires"] <= time.time():
                        raise ValueError("Истёк срок хранения исходного файла")
                    next_stage = "analysis" if index + 1 == row["segment_count"] else f"asr-{index+1}"
                    queue.checkpoint(job, next_stage,
                        write=lambda db: transcripts.save(db, identifier, index, text))
                elif job.stage == "analysis":
                    records.update(identifier, status="ANALYZING", error=None)
                    if os.environ.get("LLM_PAID_ENABLED") != "true":
                        raise BudgetDenied("paid analysis is disabled pending charge reconciliation")
                    maximum_charge = int(os.environ.get("LLM_MAX_ATTEMPT_KOPECKS", "0"))
                    if not 0 < maximum_charge <= auth.max_kopecks:
                        raise BudgetDenied("validated per-attempt cost bound is missing")
                    with closing(records.connect()) as db:
                        source = {part: text for part, text in db.execute(
                            "SELECT segment,text FROM transcript_segments WHERE recording=? ORDER BY segment",
                            (identifier,))}
                    transcripts.read(identifier, row["segment_count"])
                    if not any(part.strip() for part in source.values()):
                        raise ValueError("Речь не обнаружена")
                    result = analyze(llm, segments=source, instruction=(row["pending_instruction"] if reanalysis else row["instruction"]) or "",
                        model=os.environ.get("LLM_ACTIVE_MODEL", "anthropic/claude-haiku-5.5"),
                        reserve_attempt=lambda: ledger.reserve(auth, job.key + ":analysis", "base", maximum_charge),
                        settle_attempt=ledger.settle, record_request_id=ledger.attach_request_id)
                    if not row["duration_seconds"] and row["media_job"]:
                        media_result = media.get("/v1/media/jobs/" + row["media_job"])
                        media_result.raise_for_status()
                        metadata = media_result.json().get("metadata") or {}
                        records.update(identifier, duration_seconds=(int(metadata.get("duration_ms", 0)) + 999) // 1000,
                                       has_video=int(bool(metadata.get("has_video"))))
                        row["duration_seconds"] = (int(metadata.get("duration_ms", 0)) + 999) // 1000
                    document = render_minutes(result, title=row["filename"], filename=row["filename"],
                        recorded_at=datetime.fromtimestamp(row["created"], timezone.utc), duration_seconds=row["duration_seconds"])
                    name = "minutes-" + str(int(time.time() * 1000)) + ".docx"
                    draft = directory / (name + ".part")
                    draft.write_bytes(document)
                    draft.replace(directory / name)
                    queue.complete(job, write=lambda db: db.execute(
                        "UPDATE recordings SET status='COMPLETED',minutes_json=?,document=?,instruction=?,pending_instruction=NULL WHERE id=? AND deleted=0",
                        (json.dumps(result, ensure_ascii=False), name,
                         (row["pending_instruction"] if reanalysis else row["instruction"]) or "", identifier)))
                else:
                    raise ValueError("Неизвестный этап")
            except Exception as error:
                try:
                    if isinstance(error, BudgetDenied) or "charge is unknown" in str(error):
                        records.update(identifier, status="COMPLETED" if reanalysis and row["document"] else "WAITING_BUDGET",
                                       error="Требуется сверка стоимости анализа")
                        queue.fail(job, max_failures=1, retry_delay=30)
                    elif not reanalysis:
                        final = str(error) in {"Речь не обнаружена", "Истёк срок хранения исходного файла"}
                        message = str(error) if isinstance(error, CloudError) or final else "Этап обработки завершился ошибкой"
                        records.update(identifier, status="FAILED" if final else "FAILED_RETRYABLE", error=message)
                        queue.fail(job, max_failures=1 if final else 3, retry_delay=30)
                    else:
                        records.update(identifier, status="COMPLETED" if row["document"] else "WAITING_BUDGET",
                                       error="Повторный анализ не выполнен; предыдущий протокол сохранён")
                        queue.fail(job, max_failures=3, retry_delay=30)
                except (OSError, sqlite3.Error):
                    time.sleep(3)


if __name__ == "__main__":
    run()
