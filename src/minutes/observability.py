"""Bounded structured technical logging with credential redaction."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re

_SECRET_KEYS = (
    "LLM_API_KEY", "YANDEX_DISK_OAUTH_TOKEN", "ASR_SERVICE_TOKEN",
    "MEDIA_SERVICE_TOKEN", "MINUTES_AUTH_PASSWORD", "MINUTES_BASIC_AUTH_PASSWORD",
)
_SECRET_VALUES = tuple(value for key in _SECRET_KEYS if (value := os.environ.get(key)))
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*")
_TOKEN_ASSIGNMENT = re.compile(
    r"(?i)([\"']?(?:access_token|refresh_token|api_key|authorization|token|password)"
    r"[\"']?\s*[:=]\s*[\"']?)[^\s,\"']+"
)
_URL = re.compile(r"(?i)(https?://[^/\s\"'<>?]+)(?:/[^\s\"'<>?]*)?(?:\?[^\s\"'<>]*)?")


def _redact(value: str) -> str:
    value = _URL.sub(r"\1/[REDACTED]", value)
    value = _BEARER.sub(r"\1[REDACTED]", value)
    value = _TOKEN_ASSIGNMENT.sub(r"\1[REDACTED]", value)
    for secret in _SECRET_VALUES:
        value = value.replace(secret, "[REDACTED]")
    return value


class _JsonFormatter(logging.Formatter):
    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        event = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "event": _redact(str(getattr(record, "event", record.name))),
            "message": _redact(record.getMessage())[:8192],
            "logger": _redact(record.name),
            "process": record.process,
            "thread": record.threadName,
        }
        for key in ("request_id", "method", "path", "status_code", "duration_ms",
                    "recording_id", "job_key", "stage", "attempt", "error_type", "segment_count",
                    "resumed_count"):
            if (value := getattr(record, key, None)) is not None:
                event[key] = _redact(value) if isinstance(value, str) else value
        if record.exc_info:
            event["exception"] = _redact(self.formatException(record.exc_info))[:32768]
        # Serialize only after sanitizing every string field to keep JSONL valid.
        return json.dumps(event, ensure_ascii=False, separators=(",", ":"))


def configure_logging(service: str, directory: str | Path | None = None) -> logging.Logger:
    """Write one service's JSONL ring log (10 MiB x 5 backups, 60 MiB max)."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # HTTPX debug records include full URLs, which may carry public keys or
    # signed download query parameters.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    log_dir = Path(directory or os.environ.get("MINUTES_LOG_DIR", "data/logs")) / service
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / f"{service}.jsonl").resolve()
    for existing in tuple(root.handlers):
        if getattr(existing, "_minutes_service", None) != service:
            continue
        if Path(existing.baseFilename).resolve() == log_path:
            return logging.getLogger(service)
        root.removeHandler(existing)
        existing.close()

    handler = RotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024,
                                  backupCount=5, encoding="utf-8", delay=True)
    handler._minutes_service = service  # type: ignore[attr-defined]
    handler.setFormatter(_JsonFormatter(service))
    root.addHandler(handler)
    logger = logging.getLogger(service)
    logger.info("logging_started", extra={"service": service, "event": "service.started"})
    return logger
