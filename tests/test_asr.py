import os
from pathlib import Path
import tempfile
import unittest
import wave

from minutes.asr import ASRClient


class Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"requestId": "fixture", "engine": "sherpa", "text": "Тестовая запись."}


class Client:
    def post(self, path, headers, files):
        assert path == "/transcribe"
        assert headers["X-Request-Id"] == "fixture"
        assert files["audio"][1].read(4) == b"RIFF"
        return Response()


class ASRTests(unittest.TestCase):
    def test_supported_wav_and_duration_limit(self):
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as directory:
            path = Path(directory) / "segment.wav"
            client = ASRClient(Client(), "synthetic-token")
            for seconds in (1, 61):
                with wave.open(str(path), "wb") as audio:
                    audio.setnchannels(1)
                    audio.setsampwidth(2)
                    audio.setframerate(16000)
                    audio.writeframes(b"\x00\x00" * 16000 * seconds)
                if seconds == 1:
                    self.assertEqual(client.transcribe(path, "fixture"), "Тестовая запись.")
                else:
                    with self.assertRaises(ValueError):
                        client.transcribe(path, "fixture")
