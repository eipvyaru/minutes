"""Read-only Yandex Disk API with fixed folder and public-link allowlist."""

import hashlib
import re
from urllib.parse import urlsplit


_DOWNLOAD_HOST = re.compile(r"^(?:[a-z0-9-]+\.)?downloader\.(?:disk|dst)\.yandex\.(?:net|ru|com)$")
_PUBLIC_PATH = re.compile(r"/(?:d|i)/[a-zA-Z0-9_-]+/?")


def _safe_parts(value: str):
    if not isinstance(value, str) or not value or len(value) > 16_384 or any(ord(c) < 33 for c in value):
        raise ValueError("invalid Yandex URL")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or "@" in parsed.netloc
                or parsed.port not in {None, 443} or parsed.fragment or "\\" in value):
            raise ValueError("invalid Yandex URL")
        return parsed
    except ValueError:
        raise ValueError("invalid Yandex URL") from None


class YandexDisk:
    folder = "disk:/minutes-ai-run"

    def __init__(self, client, token: str):
        self.client = client
        self.headers = {"Authorization": f"OAuth {token}"}

    def account(self):
        response = self.client.get("/v1/disk/", headers=self.headers, params={"fields": "user.uid"})
        response.raise_for_status()
        uid = response.json().get("user", {}).get("uid")
        if type(uid) not in (str, int) or not str(uid).isdigit():
            raise ValueError("Yandex account identifier unavailable")
        return hashlib.sha256(("yadisk:" + str(uid)).encode()).hexdigest()

    def files(self):
        offset = 0
        while True:
            response = self.client.get(
                "/v1/disk/resources", headers=self.headers,
                params={"path": self.folder, "limit": 100, "offset": offset},
            )
            response.raise_for_status()
            embedded = response.json()["_embedded"]
            items = embedded["items"]
            for item in items:
                if item.get("type") == "file" and self.is_child(item.get("path", "")):
                    yield item
            offset += len(items)
            if offset >= embedded["total"]:
                break
            if not items:
                raise ValueError("Yandex pagination made no progress")

    @classmethod
    def is_child(cls, path: str) -> bool:
        if not isinstance(path, str) or "/" not in path or "\\" in path:
            return False
        parent, name = path.rsplit("/", 1)
        return parent == cls.folder and name not in {"", ".", ".."} and not any(ord(c) < 32 for c in name)

    @staticmethod
    def validate_public_url(public_url: str):
        parsed = _safe_parts(public_url)
        if (parsed.hostname not in {"disk.yandex.ru", "disk.yandex.com", "yadi.sk"}
                or not _PUBLIC_PATH.fullmatch(parsed.path)):
            raise ValueError("unsupported public Yandex Disk link")

    def public_resource(self, public_url: str):
        self.validate_public_url(public_url)
        response = self.client.get(
            "/v1/disk/public/resources", params={"public_key": public_url},
        )
        response.raise_for_status()
        return response.json()

    def public_download(self, public_url: str):
        self.validate_public_url(public_url)
        response = self.client.get(
            "/v1/disk/public/resources/download", params={"public_key": public_url},
        )
        response.raise_for_status()
        return self._download_url(response.json())

    def private_resource(self, path: str):
        if not self.is_child(path):
            raise ValueError("file is outside the project directory")
        response = self.client.get("/v1/disk/resources", headers=self.headers, params={"path": path})
        response.raise_for_status()
        value = response.json()
        if value.get("path") != path or value.get("type") != "file":
            raise ValueError("Yandex returned a different file")
        return value

    def private_download(self, path: str):
        if not self.is_child(path):
            raise ValueError("file is outside the project directory")
        response = self.client.get(
            "/v1/disk/resources/download", headers=self.headers, params={"path": path},
        )
        response.raise_for_status()
        return self._download_url(response.json())

    @staticmethod
    def _download_url(payload):
        href = payload["href"]
        parsed = _safe_parts(href)
        host = parsed.hostname or ""
        if not _DOWNLOAD_HOST.fullmatch(host) and not re.fullmatch(
                r"[a-z0-9-]+\.storage\.yandex(?:cloud\.net|\.net|\.ru)", host):
            raise ValueError("unexpected Yandex download endpoint")
        return href

    @staticmethod
    def download_accepts_oauth(href):
        return bool(_DOWNLOAD_HOST.fullmatch(_safe_parts(href).hostname or ""))
