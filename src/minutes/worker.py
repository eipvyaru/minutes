"""Single worker with recoverable media and ASR checkpoints."""

from contextlib import closing
import asyncio
import logging
import os
import shutil
import sqlite3
import time
from threading import Event, Thread
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from minutes.asr import ASRClient, TranscriptionCancelled
from minutes.jobs import JobQueue
from minutes.budget import BudgetLedger, BudgetDenied
from minutes.analysis import AnalysisCancelled, analyze_cancellable, conservative_charge_kopecks
from minutes.minutes_document import render_minutes
from minutes.recordings import Recordings
from minutes.settings import Settings
from minutes.transcripts import Transcripts
from minutes.cloud import CloudService
from minutes.cloud import CloudError
from minutes.observability import configure_logging

CLOUD_RETRY_SECONDS = 15
logger = logging.getLogger("worker")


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
                logger.exception("source_expiry_sweep_failed", extra={"event": "maintenance.sweep_failed"})
                pass
            stop.wait(10)


def resume_authorized_analyses(database, logger):
    """Release jobs held only by the former app-vs-test authorization gate."""
    with closing(sqlite3.connect(database, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        waiting = db.execute("""
            SELECT id FROM recordings
            WHERE deleted=0 AND status='WAITING_BUDGET'
              AND analysis_scope='UNAUTHORIZED_AUTOMATION'
              AND error='Ожидает интерактивного запуска пользователем'
        """).fetchall()
        resumed = 0
        for row in waiting:
            identifier = row["id"]
            changed = db.execute("""
                UPDATE recordings SET analysis_scope='INTERACTIVE',error=NULL
                WHERE id=? AND EXISTS (
                    SELECT 1 FROM jobs WHERE job_key=? AND stage='analysis' AND state='failed'
                )
            """, (identifier, identifier + ":initial")).rowcount
            if changed:
                db.execute("""
                UPDATE jobs SET state='pending',available_at=?,failures=0,expired_claims=0,
                    lease=NULL,lease_until=NULL
                WHERE job_key=? AND stage='analysis' AND state='failed'
                """, (time.time(), identifier + ":initial"))
                resumed += 1
    if resumed:
        logger.info("authorized_analyses_resumed", extra={"event": "analysis.legacy_jobs_resumed",
                    "resumed_count": resumed})
    return resumed


def heartbeat_worker(queue, logger, stop: Event, *, interval: float = 5):
    """Keep readiness current even while a long ASR/LLM stage is running."""
    while not stop.is_set():
        try:
            queue.heartbeat()
        except sqlite3.Error:
            logger.exception("worker_heartbeat_failed", extra={"event": "worker.heartbeat_failed"})
        stop.wait(interval)


def run():
    settings = Settings.from_environment()
    logger = configure_logging("worker", settings.data / "logs")
    settings.data.mkdir(parents=True, exist_ok=True)
    database = settings.data / "minutes.db"
    queue = JobQueue(database)
    records = Recordings(database)
    transcripts = Transcripts(database)
    cloud = CloudService(database, os.environ.get("YANDEX_DISK_OAUTH_TOKEN", ""))
    ledger = BudgetLedger(database)
    for store in (queue, records, transcripts):
        store.initialize()
    queue.cap_pending_delay("cloud", CLOUD_RETRY_SECONDS)
    ledger.initialize()
    try:
        if ledger.remove_interactive_expiry():
            logger.info("interactive_authorization_expiry_removed", extra={
                "event": "budget.interactive_expiry_removed", "stage": "INTERACTIVE",
            })
    except BudgetDenied:
        # Legacy or unreconciled authorizations must not prevent the worker
        # from serving media, ASR, cleanup, and other queue work.
        logger.warning("interactive_authorization_expiry_not_changed", extra={
            "event": "budget.interactive_expiry_not_changed", "stage": "INTERACTIVE",
        })
    cloud.initialize()
    resume_authorized_analyses(database, logger)
    logger.info("worker_ready", extra={"event": "service.ready"})
    heartbeat_stop = Event()
    Thread(target=heartbeat_worker, args=(queue, logger, heartbeat_stop),
           name="worker-heartbeat", daemon=True).start()
    Thread(target=cloud.run_scanner, args=(Event(),), daemon=True).start()
    Thread(target=expire_sources, args=(settings, records, Event()), daemon=True).start()
    # An authorization and its physical attempts must travel together in the
    # authoritative ledger. A fresh environment must never reset either quota.
    interactive_auth = ledger.get_authorization("INTERACTIVE")
    with httpx.Client(base_url=settings.media_url, timeout=180,
                      headers={"X-Media-Token": settings.media_token}) as media, \
            httpx.Client(base_url=os.environ.get("LLM_BASE_URL", "https://api.kodikrouter.ru/v1"),
                         timeout=120, headers={"Authorization": "Bearer " + os.environ.get("LLM_API_KEY", "")}) as llm:
        async def transcribe(segment, request_id, identifier):
            async with httpx.AsyncClient(base_url=settings.asr_url, timeout=600) as client:
                return await ASRClient(client, settings.asr_token).transcribe_cancellable(
                    segment, request_id, cancelled=lambda: records.get(identifier) is None)
        while True:
            try:
                with closing(records.connect()) as db:
                    cleanup = db.execute("SELECT * FROM cleanup_jobs").fetchall()
                rows = records.list()
            except sqlite3.Error:
                logger.exception("queue_poll_failed", extra={"event": "queue.poll_failed"})
                time.sleep(3)
                continue
            for item in cleanup:
                try:
                    # The recording id is the Media API idempotency key. Deleting
                    # by key also cleans an upload whose POST response was lost.
                    response = media.delete("/v1/media/jobs/idempotency/" + item["recording"])
                    if response.status_code == 404 and item["media_job"]:
                        # Compatibility with a previously deployed Media API:
                        # retain the idempotent cleanup when it lacks the key route.
                        response = media.delete("/v1/media/jobs/" + item["media_job"])
                        if response.status_code not in {204, 404, 410}:
                            continue
                    elif response.status_code not in {204, 410}:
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
                    if row["job_stage"] == "cloud" and row["status"] == "FAILED_RETRYABLE":
                        if row["expires"] <= time.time():
                            records.update(row["id"], status="FAILED", error="Истёк срок ожидания файла из Яндекс Диска")
                            queue.cancel(row["id"] + ":initial")
                        elif row["job_state"] == "failed":
                            # Older workers exhausted cloud imports after three
                            # retries. Reopen them so connectivity checks resume.
                            queue.requeue_failed(row["id"] + ":initial")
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
            logger.info("job_claimed", extra={"event": "job.claimed", "recording_id": identifier,
                                               "job_key": job.key, "stage": job.stage,
                                               "attempt": job.failures + 1})
            try:
                row = records.get(identifier)
            except sqlite3.Error:
                time.sleep(3)
                continue
            if row is None:
                logger.warning("job_recording_missing", extra={"event": "job.recording_missing",
                              "recording_id": identifier, "job_key": job.key, "stage": job.stage})
                queue.cancel(job.key)
                continue
            # Application work (including automatic cloud scans) uses the
            # OWNER-authorized INTERACTIVE scope. CODEX test limits are tracked
            # separately and never gate application processing.
            auth = interactive_auth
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
                        media.delete("/v1/media/jobs/idempotency/" + identifier)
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
                            "UPDATE recordings SET segment_count=?,status='TRANSCRIBING',duration_seconds=?,has_video=?,media_segments_json=? WHERE id=? AND deleted=0",
                            (count, (int(metadata.get("duration_ms", 0)) + 999) // 1000,
                             int(bool(metadata.get("has_video"))), json.dumps(result["segments"]), identifier)))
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
                        text = asyncio.run(transcribe(segment, f"{identifier}-{index}", identifier))
                    finally:
                        segment.unlink(missing_ok=True)
                    if row["expires"] <= time.time():
                        raise ValueError("Истёк срок хранения исходного файла")
                    next_stage = "analysis" if index + 1 == row["segment_count"] else f"asr-{index+1}"
                    queue.checkpoint(job, next_stage,
                        write=lambda db: transcripts.save(db, identifier, index, text))
                elif job.stage == "analysis":
                    records.update(identifier, status="ANALYZING", error=None)
                    if auth is None:
                        raise BudgetDenied("interactive analysis authorization is unavailable")
                    maximum_charge = int(os.environ.get("LLM_MAX_ATTEMPT_KOPECKS", "0"))
                    if not auth.no_cap and not 0 < maximum_charge <= auth.max_kopecks:
                        raise BudgetDenied("validated per-attempt cost bound is missing")
                    with closing(records.connect()) as db:
                        raw_source = {part: text for part, text in db.execute(
                            "SELECT segment,text FROM transcript_segments WHERE recording=? ORDER BY segment",
                            (identifier,))}
                    from minutes.transcripts import merge_overlaps
                    manifest = json.loads(row["media_segments_json"] or "[]")
                    source = merge_overlaps(raw_source, manifest)
                    transcripts.read(identifier, row["segment_count"], manifest=manifest)
                    if not any(part.strip() for part in source.values()):
                        raise ValueError("Речь не обнаружена")
                    instruction = (row["pending_instruction"] if reanalysis else row["instruction"]) or ""
                    model = os.environ.get("LLM_ACTIVE_MODEL", "anthropic/claude-haiku-5.5")
                    if model != "anthropic/claude-haiku-5.5":
                        raise BudgetDenied("model differs from OWNER-approved tariff")
                    catalog = llm.get("/catalog/models/anthropic/claude-haiku-5.5")
                    catalog.raise_for_status()
                    price = catalog.json()
                    try:
                        input_price = Decimal(str(price["input_price_per_1m"]))
                        output_price = Decimal(str(price["output_price_per_1m"]))
                    except (KeyError, InvalidOperation):
                        raise BudgetDenied("catalog tariff is unavailable") from None
                    if (price.get("price_currency") != "USD"
                            or not input_price.is_finite() or not output_price.is_finite()
                            or not 0 <= input_price <= Decimal("0.10")
                            or not 0 <= output_price <= Decimal("0.50")):
                        raise BudgetDenied("catalog tariff exceeds approved envelope")
                    required_charge = conservative_charge_kopecks(source, instruction)
                    if not auth.no_cap and required_charge > maximum_charge:
                        raise BudgetDenied("serialized request exceeds per-attempt cost envelope")
                    result = asyncio.run(analyze_cancellable(llm, segments=source, instruction=instruction,
                        model=model,
                        reserve_attempt=lambda: ledger.reserve(auth, job.key + ":analysis", "base", required_charge),
                        settle_attempt=ledger.settle, record_request_id=ledger.attach_request_id,
                        cancelled=lambda: records.get(identifier) is None))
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
                logger.info("job_stage_completed", extra={"event": "job.stage_completed",
                            "recording_id": identifier, "job_key": job.key, "stage": job.stage})
            except TranscriptionCancelled:
                logger.info("transcription_cancelled", extra={"event": "asr.cancelled",
                            "recording_id": identifier, "job_key": job.key, "stage": job.stage})
                continue
            except AnalysisCancelled:
                # DELETE already fenced the queue lease and removed the card.
                # The in-flight provider attempt stays unreconciled in the ledger.
                logger.info("analysis_cancelled", extra={"event": "analysis.cancelled",
                            "recording_id": identifier, "job_key": job.key, "stage": job.stage})
                continue
            except Exception as error:
                logger.exception("job_stage_failed", extra={"event": "job.stage_failed",
                                  "recording_id": identifier, "job_key": job.key,
                                  "stage": job.stage, "attempt": job.failures + 1,
                                  "error_type": type(error).__name__})
                try:
                    if isinstance(error, BudgetDenied) or "charge is unknown" in str(error):
                        budget_message = (
                            "Ожидает интерактивного запуска пользователем"
                            if not reanalysis and row["analysis_scope"] != "INTERACTIVE"
                            else "Требуется сверка стоимости анализа"
                        )
                        records.update(identifier, status="COMPLETED" if reanalysis and row["document"] else "WAITING_BUDGET",
                                       error=budget_message)
                        queue.fail(job, max_failures=1, retry_delay=30)
                    elif not reanalysis:
                        final = str(error) in {"Речь не обнаружена", "Истёк срок хранения исходного файла"}
                        message = str(error) if isinstance(error, CloudError) or final else "Этап обработки завершился ошибкой"
                        records.update(identifier, status="FAILED" if final else "FAILED_RETRYABLE", error=message)
                        if job.stage == "cloud" and not final:
                            # Keep checking connectivity with a capped backoff for
                            # the life of the queued import; receive() resumes its
                            # checksum-verified partial when the service returns.
                            queue.fail(job, max_failures=10_000, retry_delay=CLOUD_RETRY_SECONDS)
                        else:
                            queue.fail(job, max_failures=1 if final else 3, retry_delay=30)
                    else:
                        records.update(identifier, status="COMPLETED" if row["document"] else "WAITING_BUDGET",
                                       error="Повторный анализ не выполнен; предыдущий протокол сохранён")
                        queue.fail(job, max_failures=3, retry_delay=30)
                except (OSError, sqlite3.Error):
                    time.sleep(3)


if __name__ == "__main__":
    run()
