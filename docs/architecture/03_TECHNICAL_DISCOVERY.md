# DZ07 — Minutes AI
Редакция 0.2 | 27.11.2026

Статус: DESK_RESEARCH_COMPLETE / RUNTIME_POC_PENDING. Источники ниже — ссылки из проведённого исследования; в этой редакции не выполнялась повторная онлайн-проверка, установка или аудит кода.
## Результаты и выбор
| Компонент | Ссылка | Решение/основание |
|---|---|---|
| GigaAM v3 punct / Sherpa-ONNX | https://github.com/k2-fsa/sherpa-onnx | Существующий ASR по отчёту OWNER; не устанавливать второй экземпляр. Проверить контракт, модель, ресурсы. |
| FFmpeg/FFprobe | https://ffmpeg.org/ | Локальные декодирование, метаданные, нормализация, сегментация. LGPL/GPL зависит от сборки. |
| Silero VAD | https://github.com/snakers4/silero-vad | MIT; предпочтительно через Sherpa-ONNX; проверить на VPS, отдельный компактный asset. |
| WebRTC VAD | https://github.com/wiseman/py-webrtcvad | Резерв, малая нагрузка; проверить лицензию и Python wheel. |
| silencedetect | https://ffmpeg.org/ffmpeg-filters.html | Резерв без модели, тишина не эквивалентна отсутствию речи. |
| persist-queue | https://github.com/peter-wangxu/persist-queue | SQLiteAckQueue, кандидат; проверить аварийный recovery и лицензию. |
| Huey | https://github.com/coleifer/huey | SQLite, scheduler/retry, резерв; выполняемые задачи могут теряться при аварии. |
| FastAPI/Pydantic/HTTPX | https://fastapi.tiangolo.com/ | Python HTTP API, схемы, клиент; без отдельного Node. |
| SQLite/SQLAlchemy/Alembic | https://www.sqlite.org/ | БД, транзакции, миграции, durable jobs — источник истины. |
| YaDisk | https://yadisk.readthedocs.io/ | Кандидат OAuth/list/download/public; HTTPX REST fallback. |
| python-docx | https://python-docx.readthedocs.io/ | DOCX. |
| Tabler UI | https://github.com/tabler/tabler | MIT, адаптивные карточки, формы; локальные assets. |
| HTMX | https://htmx.org/ | BSD-0-Clause, обновление HTML. |
| FilePond | https://github.com/pqina/filepond | MIT, upload/chunks; серверный протокол реализовать и проверить. |
| GitHub Actions | https://github.com/actions/starter-workflows | Python CI, checkout/setup-python; сборка Docker для тестов, release package для VPS. |
| Docker Actions | https://github.com/docker/build-push-action | Проверка сборки без публикации образов. GHCR исключён. |
| SSH | https://github.com/appleboy/ssh-action | Пример готового action; предпочесть стандартный SSH, pin host key. |
| FFmpeg API | https://github.com/samisalkosuo/ffmpeg-api | Node REST, частичное покрытие, не выбран. |
| Rendiff | https://github.com/rendiffdev/rendiff-dev | FastAPI, фоновые задачи, избыточность; не выбран. |
| Manor Minutes | https://github.com/manor-os/minutes | PostgreSQL/MinIO и другая ASR; не устанавливать целиком. |
| OpenMinutes | https://github.com/dennisklappe/openminutes | Возможные идеи; AGPL, не заимствовать код без проверки. |
| Meet2Notes | https://github.com/estebanstifli/Meet2Notes | Идеи шаблонов, ресурсы не подтверждены; не устанавливать. |
## Вывод
Готовые библиотеки сокращают реализацию VAD, UI, очереди, API, CI. Готовый общий Media Service с полным покрытием не подтверждён: использовать существующий совместимый либо минимальный FastAPI сервис. Whisper/faster-whisper/Speaches, локальная LLM, диаризация исключены из R1. Не отправлять записи наружу. Бесплатность библиотек не гарантирует бесплатность VPS, LLM и сторонних сервисов; проверить лицензии конкретных версий, SBOM/NOTICE, тариф и квоты.
## PoC
P01: сравнить Silero/Sherpa, WebRTC, FFmpeg на одинаковых русских фрагментах с ручным эталоном; измерить WER, пропуски/дубли на границах, RAM/CPU. P02: kill worker до/после commit/ACK, восстановление без дубликатов. P03: реальный существующий ASR, 120 минут, ≤12 часов целевой предел, без OOM и деградации соседних сервисов; фиксировать baseline и показатели. P04: UI и большой upload, обрыв/возобновление, ПК/смартфон. P05: CI push/PR, сборка, deployment dry-run и rollback на изолированном тесте. P06: OAuth read-only, публичная ссылка, пагинация, стабильность ID, 10s/backoff. P07: LLM на эталонных русских совещаниях, проверка решений/задач/сроков/инъекций и токенов, после budget gate. P08: FFmpeg codec/metadata и совместимость ASR WAV, отсутствие передачи записей наружу.
Первые технические шаги — read-only inventory; нагрузочные и платные тесты только после отдельного разрешения на соответствующие операции. Нет доказанной production feasibility до PoC.
