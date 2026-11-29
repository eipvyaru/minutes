FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c AS dependencies

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.lock ./
RUN python -m pip install --require-hashes --only-binary=:all: -r requirements.lock \
    && python -m pip check
RUN groupadd --gid 10001 runtime \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin runtime

FROM dependencies AS app
COPY src/minutes/ ./src/minutes/
COPY templates/ ./templates/
USER 10001:10001
EXPOSE 8797
CMD ["python", "-m", "uvicorn", "minutes.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8797", "--no-access-log"]

FROM dependencies AS ffmpeg
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg=7:5.1.9-0+deb12u1 \
    && rm -rf /var/lib/apt/lists/*

FROM ffmpeg AS media
COPY src/media_service/ ./src/media_service/
COPY src/minutes/__init__.py ./src/minutes/__init__.py
COPY src/minutes/observability.py ./src/minutes/observability.py
USER 10001:10001
EXPOSE 8798
CMD ["python", "-m", "uvicorn", "media_service.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8798", "--no-access-log"]

FROM ffmpeg AS test
COPY src/ ./src/
COPY templates/ ./templates/
COPY tests/ ./tests/
COPY deploy/scripts/backup_tools.py deploy/scripts/verify_media_contract.py ./deploy/scripts/
ENV MINUTES_TEST_TMP=/scratch \
    TMPDIR=/scratch
USER 10001:10001
CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-v"]
