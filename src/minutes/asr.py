"""Client for the existing shared ASR service."""

import asyncio
from contextlib import suppress
from pathlib import Path
import wave


class TranscriptionCancelled(Exception):
    """The recording was deleted while its ASR request was active."""


class ASRClient:
    def __init__(self, client, token: str):
        self.client = client
        self.token = token

    @staticmethod
    def _validate(path: Path):
        if path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("ASR segment exceeds 8 MiB")
        with wave.open(str(path), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                raise ValueError("ASR requires mono PCM16 at 16 kHz")
            if not 0 < audio.getnframes() <= 60 * 16000:
                raise ValueError("ASR segment duration outside limits")

    def transcribe(self, path: Path, request_id: str) -> str:
        self._validate(path)
        with path.open("rb") as stream:
            response = self.client.post(
                "/transcribe", headers={"X-ASR-Token": self.token, "X-Request-Id": request_id},
                files={"audio": ("segment.wav", stream, "audio/wav")},
            )
        return self._transcript(response, request_id)

    async def transcribe_cancellable(self, path: Path, request_id: str, cancelled) -> str:
        if cancelled():
            raise TranscriptionCancelled
        self._validate(path)
        with path.open("rb") as stream:
            request = asyncio.create_task(self.client.post(
                "/transcribe", headers={"X-ASR-Token": self.token, "X-Request-Id": request_id},
                files={"audio": ("segment.wav", stream, "audio/wav")},
            ))
            try:
                while True:
                    await asyncio.wait({request}, timeout=0.25)
                    if cancelled():
                        raise TranscriptionCancelled
                    if request.done():
                        return self._transcript(request.result(), request_id)
            finally:
                if not request.done():
                    request.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await request

    @staticmethod
    def _transcript(response, request_id: str) -> str:
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid ASR response object")
        if payload.get("code") == "NO_SPEECH" and payload.get("requestId") == request_id:
            return ""
        response.raise_for_status()
        if payload.get("requestId") != request_id or payload.get("engine") != "sherpa":
            raise ValueError("unexpected ASR response identity")
        text = payload.get("text")
        if not isinstance(text, str):
            raise ValueError("invalid ASR transcript")
        return text
