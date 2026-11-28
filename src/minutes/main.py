"""Authenticated local web entry point, exposed through the production proxy."""

from contextlib import asynccontextmanager
import asyncio
import hmac
import os
from pathlib import Path
import secrets
import shutil
import hashlib
from uuid import uuid4
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from minutes.jobs import JobQueue
from minutes.recordings import Recordings
from minutes.transcripts import Transcripts
from minutes.cloud import CloudService, cloud_router


def create_app():
    data = Path(os.environ.get("MINUTES_DATA_DIR", "data")).resolve()
    csrf = secrets.token_urlsafe(32)
    recordings = Recordings(data / "minutes.db")
    jobs = JobQueue(data / "minutes.db")
    transcripts = Transcripts(data / "minutes.db")
    cloud = CloudService(data / "minutes.db", os.environ.get("YANDEX_DISK_OAUTH_TOKEN", ""))
    upload_locks = {}

    @asynccontextmanager
    async def lifespan(app):
        data.mkdir(parents=True, exist_ok=True)
        for store in (jobs, recordings, transcripts):
            store.initialize()
        cloud.initialize()
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    app.include_router(cloud_router(cloud))
    templates = Jinja2Templates(directory="templates")

    @app.middleware("http")
    async def security(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode("utf-8"), csrf.encode("ascii")):
                return PlainTextResponse("Недействительный запрос", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/healthz")
    def health():
        return {"ok": True}

    @app.get("/readyz")
    def ready():
        recordings.list()
        return {"ready": True}

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        status_names = {
            "RECEIVING": "Получение файла", "RECEIVED": "Ожидает обработки",
            "SEGMENTING": "Выделение аудио", "TRANSCRIBING": "Распознавание речи",
            "ANALYZING": "Анализ совещания", "COMPLETED": "Протокол готов",
            "WAITING_BUDGET": "Ожидание анализа", "FAILED_RETRYABLE": "Ошибка обработки",
            "FAILED": "Ошибка обработки",
        }
        return templates.TemplateResponse(request=request, name="index.html",
                                          context={"csrf": csrf, "recordings": recordings.list(),
                                                   "status_names": status_names})

    @app.get("/api/v1/recordings")
    def listing():
        return recordings.list()

    @app.post("/api/v1/recordings/upload", status_code=202)
    async def upload(request: Request):
        filename = Path(unquote(request.headers.get("x-filename", "recording"))).name[:200]
        identifier = recordings.create(filename)
        directory = data / identifier
        directory.mkdir()
        total = 0
        try:
            with (directory / "source.part").open("xb") as output:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > 2_000_000_000:
                        raise HTTPException(413, "Файл превышает 2 ГБ")
                    if shutil.disk_usage(data).free < len(chunk) + 256 * 1024 * 1024:
                        raise HTTPException(507, "Недостаточно места")
                    output.write(chunk)
            if total == 0:
                raise HTTPException(422, "Пустой файл")
            (directory / "source.part").replace(directory / "source")
            if not recordings.mark_received(identifier):
                raise HTTPException(409, "Загрузка отменена")
            return {"id": identifier}
        except BaseException:
            shutil.rmtree(directory)
            recordings.update(identifier, status="FAILED", error="Загрузка прервана")
            raise

    @app.post("/api/v1/uploads", status_code=201)
    async def start_upload(request: Request):
        body = await request.json()
        filename, size = body.get("filename"), body.get("size")
        if not isinstance(filename, str) or not filename or type(size) is not int or not 0 < size <= 2_000_000_000:
            raise HTTPException(422, "Неверный файл или размер")
        identifier = recordings.create(Path(filename).name[:200])
        (data / identifier).mkdir()
        (data / identifier / "expected-size").write_text(str(size), encoding="ascii")
        return {"id": identifier, "offset": 0}

    @app.patch("/api/v1/uploads/{identifier}")
    async def append_upload(identifier: str, request: Request):
        async with upload_locks.setdefault(identifier, asyncio.Lock()):
            row = recordings.get(identifier)
            if not row or row["status"] != "RECEIVING":
                raise HTTPException(404)
            part = data / identifier / "source.part"
            expected = int((data / identifier / "expected-size").read_text(encoding="ascii"))
            offset = part.stat().st_size if part.exists() else 0
            if request.headers.get("upload-offset") != str(offset):
                raise HTTPException(409, "Смещение загрузки изменилось")
            with part.open("ab") as output:
                async for chunk in request.stream():
                    if output.tell() + len(chunk) > expected:
                        raise HTTPException(413)
                    if shutil.disk_usage(data).free < len(chunk) + 256 * 1024 * 1024:
                        raise HTTPException(507, "Недостаточно места")
                    output.write(chunk)
            return {"offset": part.stat().st_size}

    @app.get("/api/v1/uploads/{identifier}")
    def upload_offset(identifier: str):
        row = recordings.get(identifier)
        if not row or row["status"] != "RECEIVING":
            raise HTTPException(404)
        part = data / identifier / "source.part"
        return {"offset": part.stat().st_size if part.exists() else 0}

    @app.post("/api/v1/uploads/{identifier}/complete", status_code=202)
    async def finish_upload(identifier: str, request: Request):
      async with upload_locks.setdefault(identifier, asyncio.Lock()):
        row = recordings.get(identifier)
        if not row or row["status"] != "RECEIVING":
            raise HTTPException(404)
        body = await request.json()
        part = data / identifier / "source.part"
        expected = int((data / identifier / "expected-size").read_text(encoding="ascii"))
        if not part.exists() or part.stat().st_size != expected or body.get("size") != expected:
            raise HTTPException(409, "Загрузка не завершена")
        digest = hashlib.sha256()
        tree_digest = hashlib.sha256()
        with part.open("rb") as source:
            while block := source.read(4 * 1024 * 1024):
                digest.update(block)
                tree_digest.update(hashlib.sha256(block).digest())
        if body.get("sha256") is not None and digest.hexdigest() != body.get("sha256"):
            raise HTTPException(422, "Контрольная сумма не совпала")
        if body.get("tree_sha256") is not None and tree_digest.hexdigest() != body.get("tree_sha256"):
            raise HTTPException(422, "Контрольная сумма не совпала")
        part.replace(data / identifier / "source")
        if not recordings.mark_received(identifier):
            raise HTTPException(409, "Загрузка отменена")
        (data / identifier / "expected-size").unlink(missing_ok=True)
        upload_locks.pop(identifier, None)
        return {"id": identifier}

    @app.get("/api/v1/recordings/{identifier}")
    def detail(identifier: str):
        row = recordings.get(identifier)
        if row is None:
            raise HTTPException(404)
        return row

    @app.post("/api/v1/recordings/{identifier}/reanalyze", status_code=202)
    async def reanalyze(identifier: str, request: Request):
        row = recordings.get(identifier)
        if not row or not row["segment_count"]:
            raise HTTPException(409, "Стенограмма ещё не готова")
        try:
            transcripts.read(identifier, row["segment_count"])
        except ValueError:
            raise HTTPException(409, "Стенограмма ещё не готова")
        instruction = (await request.json()).get("instruction", "")
        if not isinstance(instruction, str) or len(instruction) > 500:
            raise HTTPException(422, "Уточнение темы слишком длинное")
        with recordings.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE job_key LIKE ? AND state IN ('pending','running')",
                          (identifier + ":reanalysis:%",)).fetchone():
                raise HTTPException(409, "Повторный анализ уже выполняется")
            db.execute("UPDATE recordings SET pending_instruction=? WHERE id=? AND deleted=0",
                       (instruction, identifier))
            db.execute("INSERT INTO jobs(job_key,stage) VALUES(?, 'analysis')",
                       (identifier + ":reanalysis:" + uuid4().hex,))
        return {"id": identifier, "status": "REANALYZING"}

    @app.delete("/api/v1/recordings/{identifier}", status_code=204)
    def delete(identifier: str):
        if recordings.get(identifier) is None:
            raise HTTPException(404)
        recordings.delete(identifier)
        directory = data / identifier
        if directory.exists():
            shutil.rmtree(directory)

    @app.get("/api/v1/recordings/{identifier}/transcript")
    def transcript(identifier: str):
        row = recordings.get(identifier)
        if not row or not row["segment_count"]:
            raise HTTPException(404)
        try:
            text = transcripts.read(identifier, row["segment_count"])
        except ValueError:
            raise HTTPException(409, "Распознавание ещё не завершено")
        return PlainTextResponse(text,
                                 headers={"Content-Disposition": 'attachment; filename="transcript.txt"'})

    @app.get("/api/v1/recordings/{identifier}/minutes")
    def document(identifier: str):
        row = recordings.get(identifier)
        if not row or not row["document"]:
            raise HTTPException(404)
        return FileResponse(data / identifier / row["document"], filename="minutes.docx")

    return app
