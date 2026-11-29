"""Authenticated streaming API for local FFmpeg processing."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hmac import compare_digest
import json
from math import isfinite
import os
from pathlib import Path
from threading import Event
import time

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect
from uuid import uuid4

from .processing import MAX_UPLOAD_BYTES, MediaError, Tools
from .store import MediaStore, RETENTION_SECONDS
from minutes.observability import configure_logging

MAX_ENVELOPE = MAX_UPLOAD_BYTES + 65_536
ERROR_STATUS = {
    "unauthorized": 401, "invalid_upload": 400, "empty_file": 422,
    "file_too_large": 413, "low_disk": 507,
    "not_found": 404, "expired": 410, "media_unavailable": 503,
}


async def receive_upload(
    request: Request, path: Path, store: MediaStore, received: float,
) -> float:
    content_type, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary", b"")
    if content_type != b"multipart/form-data" or not 1 <= len(boundary) <= 70:
        raise MediaError("invalid_upload", "Ожидается multipart/form-data.")

    values = {}
    seen = set()
    name = None
    finished = False
    file_size = envelope_size = header_size = 0
    field_value = bytearray()
    header_name = bytearray()
    header_value = bytearray()
    headers = {}
    deadline = received + RETENTION_SECONDS
    loop = asyncio.get_running_loop()
    upload_timeout = asyncio.timeout(3 * 60 * 60)

    def invalid() -> MediaError:
        return MediaError("invalid_upload", "Некорректные поля multipart-загрузки.")

    def part_begin() -> None:
        nonlocal name
        name = None
        field_value.clear()
        headers.clear()

    def append_header(buffer: bytearray, data: bytes, start: int, end: int) -> None:
        nonlocal header_size
        header_size += end - start
        if header_size > 8192:
            raise invalid()
        buffer.extend(data[start:end])

    def header_end() -> None:
        key = bytes(header_name).lower()
        if key in headers:
            raise invalid()
        headers[key] = bytes(header_value)
        header_name.clear()
        header_value.clear()

    def headers_finished() -> None:
        nonlocal name
        disposition, params = parse_options_header(headers.get(b"content-disposition", b""))
        name = params.get(b"name")
        if disposition != b"form-data" or name not in {b"file", b"profile", b"expires_at"}:
            raise invalid()
        if name in seen:
            raise invalid()
        if name == b"expires_at" and b"file" in seen:
            raise invalid()
        seen.add(name)

    def part_data(data: bytes, start: int, end: int) -> None:
        nonlocal file_size
        length = end - start
        if name == b"file":
            file_size += length
            if file_size > MAX_UPLOAD_BYTES:
                raise MediaError("file_too_large", "Размер файла превышает 2 ГБ.")
            store.check_disk(length)
            target.write(memoryview(data)[start:end])
        else:
            if len(field_value) + length > 64:
                raise invalid()
            field_value.extend(data[start:end])

    def part_end() -> None:
        nonlocal deadline
        if name != b"file":
            values[name] = bytes(field_value)
        if name == b"expires_at":
            try:
                requested = float(field_value)
            except ValueError as exc:
                raise invalid() from exc
            if not isfinite(requested):
                raise invalid()
            deadline = min(deadline, requested)
            remaining = deadline - time.time() - 1
            if remaining <= 0:
                raise MediaError("expired", "Срок хранения файла истёк.")
            upload_timeout.reschedule(min(upload_timeout.when(), loop.time() + remaining))

    def end() -> None:
        nonlocal finished
        finished = True

    callbacks = {
        "on_part_begin": part_begin,
        "on_header_field": lambda data, start, stop: append_header(header_name, data, start, stop),
        "on_header_value": lambda data, start, stop: append_header(header_value, data, start, stop),
        "on_header_end": header_end,
        "on_headers_finished": headers_finished,
        "on_part_data": part_data,
        "on_part_end": part_end,
        "on_end": end,
    }
    parser = MultipartParser(boundary, callbacks)
    try:
        async with upload_timeout:
            with path.open("xb") as target:
                async for chunk in request.stream():
                    envelope_size += len(chunk)
                    if envelope_size > MAX_ENVELOPE:
                        raise MediaError("file_too_large", "Размер файла превышает 2 ГБ.")
                    parser.write(chunk)
                parser.finalize()
    except TimeoutError as exc:
        if deadline <= time.time() + 1:
            raise MediaError("expired", "Срок хранения файла истёк.") from exc
        raise invalid() from exc
    except (ClientDisconnect, MultipartParseError) as exc:
        raise invalid() from exc
    if not finished or b"file" not in seen or values.get(b"profile") != b"asr":
        raise invalid()
    if not file_size:
        raise MediaError("empty_file", "Загружен пустой файл.")
    return deadline


def _configured_clients() -> dict[str, str]:
    if source := os.environ.get("MEDIA_SERVICE_CLIENTS"):
        clients = json.loads(source)
    else:
        clients = {"minutes": os.environ.get("MEDIA_SERVICE_TOKEN", "")}
    if not isinstance(clients, dict) or not clients or any(
        not isinstance(owner, str) or not owner
        or not isinstance(token, str) or not token.isascii() or len(token) < 32
        for owner, token in clients.items()
    ) or len(set(clients.values())) != len(clients):
        raise RuntimeError("Configure unique media client tokens of at least 32 ASCII characters.")
    return clients


def create_app() -> FastAPI:
    logger = configure_logging("media", Path(os.environ["MEDIA_DATA_DIR"]) / "logs")
    clients = _configured_clients()
    tools = Tools(os.environ.get("FFMPEG_BIN", "ffmpeg"), os.environ.get("FFPROBE_BIN", "ffprobe"))
    root = Path(os.environ["MEDIA_DATA_DIR"])
    store = MediaStore(root.resolve(), tools)
    shutdown = Event()
    receive_lock = asyncio.Lock()

    async def work():
        while not shutdown.is_set():
            if not await asyncio.to_thread(store.process_next, shutdown):
                await asyncio.sleep(0.5)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(work())
        app.state.worker = task
        try:
            yield
        finally:
            shutdown.set()
            await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def audit_requests(request: Request, call_next):
        request_id = uuid4().hex
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("media_request_unhandled_exception", extra={
                "event": "http.exception", "request_id": request_id,
                "method": request.method, "path": request.url.path,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            })
            raise
        extra = {"event": "http.request", "request_id": request_id,
                 "method": request.method, "path": request.url.path,
                 "status_code": response.status_code,
                 "duration_ms": round((time.perf_counter() - started) * 1000, 2)}
        log = logger.error if response.status_code >= 500 else logger.warning if response.status_code >= 400 else logger.info
        log("request_completed", extra=extra)
        return response

    def authenticate(x_media_token: str = Header(default="")) -> str:
        for owner, token in clients.items():
            if x_media_token.isascii() and compare_digest(x_media_token, token):
                return owner
        raise MediaError("unauthorized", "Требуется доступ к сервису обработки медиа.")

    @app.exception_handler(MediaError)
    async def handle_error(request: Request, error: MediaError):
        logger.warning("media_request_rejected", extra={"event": "media.request_rejected",
                      "method": request.method, "path": request.url.path,
                      "error_type": error.code})
        return JSONResponse(
            {"error": {"code": error.code, "message": str(error)}},
            status_code=ERROR_STATUS.get(error.code, 422), headers={"Cache-Control": "no-store"},
        )

    @app.get("/ready")
    async def ready(request: Request):
        live = tools.ready() and not request.app.state.worker.done()
        return JSONResponse({"ready": live}, status_code=200 if live else 503)

    @app.post("/v1/media/jobs", status_code=202)
    async def submit(
        request: Request, idempotency_key: str = Header(default=""), owner: str = Depends(authenticate),
    ):
        if not 1 <= len(idempotency_key) <= 128 or not idempotency_key.isascii():
            raise MediaError("invalid_upload", "Требуется корректный Idempotency-Key.")
        received = time.time()
        try:
            size = int(request.headers.get("content-length", 0))
        except ValueError as exc:
            raise MediaError("invalid_upload", "Некорректный Content-Length.") from exc
        if size < 0 or size > MAX_ENVELOPE:
            raise MediaError("file_too_large", "Размер файла превышает 2 ГБ.")
        async with receive_lock:
            store.ensure_key_active(owner, idempotency_key)
            if job_id := store.existing(owner, idempotency_key):
                return {"job_id": job_id}
            if not tools.ready() or request.app.state.worker.done():
                raise MediaError("media_unavailable", "Сервис обработки медиа недоступен.")
            job_id, path = store.new_upload(owner, size)
            try:
                expires = await receive_upload(request, path, store, received)
                store.submit(job_id, owner, idempotency_key, received, expires)
            finally:
                store.discard_upload(job_id)
        return {"job_id": job_id}

    @app.get("/v1/media/jobs/{job_id}")
    def status(job_id: str, response: Response, owner: str = Depends(authenticate)):
        response.headers["Cache-Control"] = "no-store"
        return store.status(owner, job_id)

    @app.get("/v1/media/jobs/{job_id}/segments/{index}")
    def segment(job_id: str, index: int, owner: str = Depends(authenticate)):
        return Response(
            store.segment(owner, job_id, index), media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    @app.delete("/v1/media/jobs/{job_id}", status_code=204)
    async def delete(job_id: str, owner: str = Depends(authenticate)):
        pending = await asyncio.to_thread(store.request_delete, owner, job_id)
        if pending:
            deadline = time.monotonic() + 10
            while await asyncio.to_thread(store.deletion_pending, job_id):
                if time.monotonic() >= deadline:
                    return Response(status_code=202)
                await asyncio.sleep(0.1)
        return Response(status_code=204)

    @app.delete("/v1/media/jobs/idempotency/{key}", status_code=204)
    async def delete_by_idempotency_key(key: str, owner: str = Depends(authenticate)):
        # Serialize with upload submission so a lost POST response cannot leave
        # an orphan created after this cleanup request has already completed.
        async with receive_lock:
            job_id, pending = await asyncio.to_thread(store.request_delete_by_key, owner, key)
        if job_id is None:
            return Response(status_code=204)
        if pending:
            deadline = time.monotonic() + 10
            while await asyncio.to_thread(store.deletion_pending, job_id):
                if time.monotonic() >= deadline:
                    return Response(status_code=202)
                await asyncio.sleep(0.1)
        return Response(status_code=204)

    return app
