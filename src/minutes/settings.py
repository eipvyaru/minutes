"""Explicit runtime configuration without logging secret values."""

from dataclasses import dataclass
import os
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    data: Path
    asr_url: str
    asr_token: str
    media_url: str
    media_token: str

    @classmethod
    def from_environment(cls):
        def service_url(key, hostname, port):
            value = os.environ[key].rstrip("/")
            parsed = urlsplit(value)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", hostname} or parsed.port != port:
                raise ValueError(f"invalid private service endpoint {key}")
            if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path:
                raise ValueError(f"invalid endpoint components {key}")
            return value

        def token(key):
            value = os.environ[key]
            if not value.strip() or "\n" in value or "\r" in value:
                raise ValueError(f"invalid credential {key}")
            return value

        return cls(
            Path(os.environ.get("MINUTES_DATA_DIR", "data")),
            service_url("ASR_SERVICE_URL", "asr", 8796), token("ASR_SERVICE_TOKEN"),
            service_url("MEDIA_SERVICE_URL", "media-service", 8798), token("MEDIA_SERVICE_TOKEN"),
        )
