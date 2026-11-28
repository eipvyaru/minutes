import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from minutes.worker import expire_sources


class WorkerTests(unittest.TestCase):
    def test_expiry_removes_source_during_independent_sweep(self):
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            data = Path(folder)
            directory = data / "recording"
            directory.mkdir()
            for name in ("source", "source.part", "segment.wav"):
                (directory / name).write_bytes(b"private")
            class Records:
                def list(self):
                    return [{"id": "recording", "expires": time.time() + 30, "media_job": "job"}]
            class Stop:
                called = False
                def is_set(self):
                    return self.called
                def wait(self, seconds):
                    self.called = True
            class Media:
                deleted = []
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass
                def delete(self, path):
                    self.deleted.append(path)
            media = Media()
            settings = SimpleNamespace(data=data, media_url="http://media", media_token="token")
            with patch("minutes.worker.httpx.Client", return_value=media):
                expire_sources(settings, Records(), Stop())
            self.assertFalse((directory / "source").exists())
            self.assertFalse((directory / "source.part").exists())
            self.assertEqual(media.deleted, ["/v1/media/jobs/job"])
