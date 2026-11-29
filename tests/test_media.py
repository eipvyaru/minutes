import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Event
import time
import unittest
from unittest.mock import patch
import wave

from media_service.processing import (
    MAX_SEGMENT_BYTES,
    SAMPLE_RATE,
    MediaError,
    Tools,
    inspect_media,
    process_media,
    segment_windows,
)
from media_service.store import MediaStore


class SegmentWindowsTests(unittest.TestCase):
    def test_silence_boundary_then_bounded_forced_overlap(self):
        windows = list(segment_windows(
            125 * SAMPLE_RATE, [(48 * SAMPLE_RATE, 50 * SAMPLE_RATE)],
        ))
        self.assertEqual(windows, [
            (0, 49 * SAMPLE_RATE, 0),
            (49 * SAMPLE_RATE, 104 * SAMPLE_RATE, 0),
            (102 * SAMPLE_RATE + SAMPLE_RATE // 2, 125 * SAMPLE_RATE, 3 * SAMPLE_RATE // 2),
        ])
        self.assertTrue(all(end - start <= 60 * SAMPLE_RATE for start, end, _ in windows))

    def test_continuous_audio_no_gaps_at_maximum_duration(self):
        windows = list(segment_windows(7200 * SAMPLE_RATE, []))
        self.assertEqual(windows[0][0], 0)
        self.assertEqual(windows[-1][1], 7200 * SAMPLE_RATE)
        for (_, previous_end, _), (start, end, overlap) in zip(windows, windows[1:]):
            self.assertEqual(previous_end - start, overlap)
            self.assertLessEqual(end - start, 60 * SAMPLE_RATE)


class PerFileLimitTests(unittest.TestCase):
    def test_duration_limit_is_applied_to_each_recording(self):
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            source = Path(folder) / "too-long.mp3"
            source.write_bytes(b"fixture")
            probe = json.dumps({
                "streams": [{"codec_type": "audio"}],
                "format": {"format_name": "mp3", "duration": "7201"},
            }).encode()
            with patch("media_service.processing._run", return_value=(probe, b"")):
                with self.assertRaisesRegex(MediaError, "120 минут"):
                    inspect_media(source, Tools(), lambda: False)


class SpoolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tools = Tools()
        self.store = MediaStore(self.root, self.tools)

    def queued(self, *, expires=None):
        now = time.time()
        job_id, path = self.store.new_upload("owner")
        path.write_bytes(b"source")
        self.store.submit(job_id, "owner", "key", now, expires or now + 900)
        return job_id, path

    def test_restart_reclaims_processing_id_and_preserves_owner(self):
        job_id, path = self.queued()
        self.assertEqual(self.store._claim()[0], job_id)
        (path.parent / "0.wav").write_bytes(b"incomplete")
        recovered = MediaStore(self.root, self.tools)
        self.assertEqual(recovered.existing("owner", "key"), job_id)
        self.assertIsNone(recovered.existing("other", "key"))
        with self.assertRaisesRegex(MediaError, "не найдено"):
            recovered.status("other", job_id)
        self.assertEqual(recovered.status("owner", job_id)["status"], "queued")
        self.assertTrue(path.exists())
        self.assertFalse((path.parent / "0.wav").exists())

    def test_delete_during_processing_fences_late_media(self):
        job_id, path = self.queued()

        def process(source, output, tools, stopped):
            self.assertFalse(stopped())
            (output / "0.wav").write_bytes(b"pending")
            self.assertTrue(self.store.request_delete("owner", job_id))
            self.assertTrue(stopped())
            return {}, [{"index": 0}]

        self.assertTrue(self.store.process_next(Event(), process))
        self.assertFalse(path.exists())
        self.assertFalse((path.parent / "0.wav").exists())
        with self.assertRaises(MediaError) as status:
            self.store.status("owner", job_id)
        self.assertEqual(status.exception.code, "expired")

    def test_delete_missing_key_persists_tombstone_against_late_submit(self):
        now = time.time()
        self.assertEqual(self.store.request_delete_by_key("owner", "late-key"), (None, False))
        recovered = MediaStore(self.root, self.tools)
        with self.assertRaises(MediaError) as deleted:
            recovered.ensure_key_active("owner", "late-key")
        self.assertEqual(deleted.exception.code, "expired")
        job_id, _path = recovered.new_upload("owner")
        with self.assertRaises(MediaError):
            recovered.submit(job_id, "owner", "late-key", now, now + 900)
        recovered.discard_upload(job_id)

    def test_expire_sweeps_old_cancelled_key_tombstones(self):
        with patch("media_service.store.time.time", return_value=100):
            self.store.request_delete_by_key("owner", "old-key")
        marker = next(self.root.glob("cancelled-*.json"))
        with patch("media_service.store.time.time", return_value=100 + 51 * 3600 + 1):
            self.store.expire()
        self.assertFalse(marker.exists())

    def test_media_queue_has_no_total_or_per_owner_job_count_cap(self):
        jobs = []
        now = time.time()
        for owner, count in (("owner", 5), ("other", 5)):
            for index in range(count):
                job_id, _path = self.store.new_upload(owner)
                self.store.submit(job_id, owner, f"{owner}-{index}", now, now + 3600)
                jobs.append(job_id)
        self.assertEqual(len(jobs), 10)
        self.assertEqual(sum(self.store.records[job]["owner"] == "owner" for job in jobs), 5)

    def test_ttl_removes_media_on_restart(self):
        now = time.time()
        job_id, path = self.queued(expires=now + 120)
        with patch("media_service.store.time.time", return_value=now + 121):
            recovered = MediaStore(self.root, self.tools)
        self.assertFalse(path.parent.exists())
        self.assertIsNone(recovered.existing("owner", "key"))


@unittest.skipUnless(
    all(find_spec(name) for name in ("fastapi", "python_multipart", "httpx")),
    "media HTTP test dependencies are not installed",
)
class MediaApiTests(unittest.TestCase):
    def test_owner_scoped_idempotency_expiry_and_delete(self):
        from fastapi.testclient import TestClient

        from media_service.main import create_app

        temporary = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(temporary.cleanup)
        clients = {"owner": "a" * 32, "other": "b" * 32}
        key_headers = {"Idempotency-Key": "recording-v1", "X-Media-Token": clients["owner"]}
        other = {"X-Media-Token": clients["other"]}
        with (
            patch.dict(os.environ, {
                "MEDIA_DATA_DIR": temporary.name,
                "MEDIA_SERVICE_CLIENTS": json.dumps(clients),
            }),
            patch.object(Tools, "ready", return_value=True),
            patch.object(MediaStore, "process_next", return_value=False),
            TestClient(create_app()) as client,
        ):
            url = "/v1/media/jobs"
            payload = {"data": {"profile": "asr"}, "files": {"file": ("../file.mp3", b"abc")}}
            self.assertEqual(client.post(url, **payload).status_code, 401)
            expired = client.post(
                url, headers=key_headers, files=payload["files"],
                data={"profile": "asr", "expires_at": str(time.time() - 1)},
            )
            self.assertEqual(expired.status_code, 410)
            created = client.post(url, headers=key_headers, **payload)
            self.assertEqual(created.status_code, 202)
            self.assertEqual(client.post(url, headers=key_headers, **payload).json(), created.json())
            resource = f"{url}/{created.json()['job_id']}"
            self.assertEqual(client.get(resource, headers=other).status_code, 404)
            self.assertEqual(client.get(resource, headers=key_headers).json()["status"], "queued")
            self.assertEqual(client.delete(f"{url}/idempotency/recording-v1", headers=key_headers).status_code, 204)
            self.assertEqual(client.get(resource, headers=key_headers).status_code, 410)
            self.assertEqual(client.post(url, headers=key_headers, **payload).status_code, 410)
            self.assertEqual(client.delete(f"{url}/idempotency/missing-key", headers=key_headers).status_code, 204)
            late_headers = {**key_headers, "Idempotency-Key": "missing-key"}
            late = client.post(url, headers=late_headers, files=payload["files"],
                               data={"profile": "asr", "expires_at": str(time.time() + 900)})
            self.assertEqual(late.status_code, 410)
            self.assertEqual(list(Path(temporary.name).rglob("*.media")), [])


@unittest.skipUnless(Tools().ready(), "ffmpeg and ffprobe are not installed")
class FFmpegFixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def generate(self, output, arguments):
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
             *arguments, "-threads", "1", str(output)],
            check=True, timeout=30, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )

    def test_real_containers_and_wav_manifest(self):
        fixtures = (
            ("mp3", False), ("m4a", False), ("mp4", True), ("webm", True),
        )
        for extension, video in fixtures:
            with self.subTest(extension=extension):
                source = self.directory / f"tone.{extension}"
                args = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
                if video:
                    args += ["-f", "lavfi", "-i", "color=size=64x64:duration=2", "-shortest"]
                self.generate(source, args)
                output = self.directory / extension
                output.mkdir()
                metadata, manifest = process_media(source, output, Tools(), lambda: False)
                self.assertEqual((metadata["format"], metadata["has_video"]), (extension, video))
                self.assertEqual(len(manifest), 1)
                segment = output / "0.wav"
                self.assertLessEqual(manifest[0]["bytes"], MAX_SEGMENT_BYTES)
                self.assertEqual(manifest[0]["sha256"], hashlib.sha256(segment.read_bytes()).hexdigest())
                with wave.open(str(segment), "rb") as audio:
                    self.assertEqual((audio.getnchannels(), audio.getframerate(), audio.getsampwidth()),
                                     (1, SAMPLE_RATE, 2))
                self.assertFalse((output / "normalized.wav").exists())

    def test_invalid_or_video_only_input(self):
        corrupt = self.directory / "misleading.mp3"
        corrupt.write_bytes(b"not audio")
        with self.assertRaises(MediaError):
            inspect_media(corrupt, Tools(), lambda: False)
        video = self.directory / "silent.mp4"
        self.generate(video, ["-f", "lavfi", "-i", "color=size=64x64:duration=1"])
        with self.assertRaises(MediaError) as error:
            inspect_media(video, Tools(), lambda: False)
        self.assertEqual(error.exception.code, "no_audio_track")
