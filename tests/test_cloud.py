from contextlib import closing
import hashlib
import os
from pathlib import Path
import tempfile
import unittest

import httpx

from minutes.cloud import API, CloudError, CloudService
from minutes.jobs import JobQueue
from minutes.recordings import Recordings
from minutes.transcripts import Transcripts


BODY = b"synthetic cloud fixture" * 15_000
INTERRUPT_AT = 300 * 1024
PARTIAL_SIZE = 256 * 1024
LINK = "https://disk.yandex.ru/d/example"
DOWNLOAD = "https://downloader.dst.yandex.ru/disk/example"
STORAGE = "https://one.storage.yandex.net/example"


class InterruptedStream(httpx.SyncByteStream):
    def __iter__(self):
        yield BODY[:INTERRUPT_AT]
        raise httpx.ReadError("synthetic connection drop")

    def close(self):
        pass


def file_entry(name, identifier, *, path=None):
    return {
        "name": name, "path": path or "disk:/minutes-ai-run/" + name,
        "type": "file", "size": len(BODY), "resource_id": identifier,
        "sha256": hashlib.sha256(BODY).hexdigest(),
    }


class FakeCloud(CloudService):
    def __init__(self, path):
        super().__init__(path, "fixture-token")
        self.files = []
        self.calls = []
        self.transfer_calls = []
        self.allow_public_download = True
        self.redirect = STORAGE
        self.api_failure = None
        self.interrupt_once = False
        self.range_status = 206
        self.invalid_range = False

    def _api(self):
        return httpx.Client(base_url=API, transport=httpx.MockTransport(self.respond))

    def _transfer_client(self):
        return httpx.Client(transport=httpx.MockTransport(self.transfer))

    def respond(self, request):
        path = request.url.path
        self.calls.append((path, str(request.url.query)))
        if self.api_failure is not None:
            return httpx.Response(self.api_failure, headers={"Retry-After": "180"})
        if path.startswith("/v1/disk/public/"):
            assert "authorization" not in request.headers
            if path.endswith("/download"):
                return httpx.Response(200, json={"href": DOWNLOAD}) if self.allow_public_download else httpx.Response(403)
            return httpx.Response(200, json=file_entry("public.mp4", "public", path="/"))
        assert request.headers["Authorization"] == "OAuth fixture-token"
        if path == "/v1/disk/":
            return httpx.Response(200, json={"user": {"uid": "12345"}})
        if path.endswith("/download"):
            return httpx.Response(200, json={"href": DOWNLOAD})
        selected = request.url.params["path"]
        if selected != "disk:/minutes-ai-run":
            entry = next(row for row in self.files if row["path"] == selected)
            return httpx.Response(200, json=entry)
        offset = int(request.url.params["offset"])
        return httpx.Response(200, json={"_embedded": {
            "items": self.files[offset:offset+1],
            "total": len(self.files),
        }})

    def transfer(self, request):
        range_header = request.headers.get("Range")
        self.transfer_calls.append((str(request.url), request.headers.get("Authorization"), range_header))
        if str(request.url) == DOWNLOAD:
            return httpx.Response(302, headers={"Location": self.redirect})
        if self.interrupt_once:
            self.interrupt_once = False
            return httpx.Response(200, headers={"Content-Length": str(len(BODY))},
                                  stream=InterruptedStream())
        if range_header:
            offset = int(range_header.removeprefix("bytes=").removesuffix("-"))
            tail = BODY[offset:]
            if self.range_status == 416:
                return httpx.Response(416)
            if self.range_status == 200:
                return httpx.Response(200, headers={"Content-Length": str(len(BODY))},
                                      stream=httpx.ByteStream(BODY))
            return httpx.Response(206, headers={
                "Content-Length": str(len(tail)),
                "Content-Range": (f"bytes {offset + 1}-{len(BODY)-1}/{len(BODY)}" if self.invalid_range
                                  else f"bytes {offset}-{len(BODY)-1}/{len(BODY)}"),
            }, stream=httpx.ByteStream(tail))
        return httpx.Response(200, headers={"Content-Length": str(len(BODY))},
                              stream=httpx.ByteStream(BODY))


class CloudTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        database = self.data / "state.db"
        self.jobs = JobQueue(database)
        self.recordings = Recordings(database)
        self.cloud = FakeCloud(database)
        for service in (self.jobs, self.recordings, Transcripts(database), self.cloud):
            service.initialize()

    def test_public_checks_permission_before_enqueue_and_never_uses_oauth(self):
        self.cloud.allow_public_download = False
        with self.assertRaises(httpx.HTTPStatusError):
            self.cloud.import_public(LINK)
        self.assertEqual(self.recordings.list(), [])
        self.cloud.allow_public_download = True
        identifier = self.cloud.import_public(LINK)
        job = self.jobs.claim(lease_seconds=900)
        self.assertEqual(job.stage, "cloud")
        received = self.cloud.receive(identifier, self.data / identifier)
        self.assertEqual((self.data / identifier / "source").read_bytes(), BODY)
        self.jobs.checkpoint(
            job, "media", write=lambda db: self.cloud.received(db, identifier, received),
        )
        self.assertEqual(self.recordings.get(identifier)["status"], "RECEIVED")
        self.assertEqual(self.cloud.transfer_calls, [(DOWNLOAD, None, None), (STORAGE, None, None)])

    def test_oauth_pagination_and_uncredentialed_redirect(self):
        self.cloud.files = [
            file_entry("hidden.mp3", "hidden", path="disk:/minutes-ai-run/sub/hidden.mp3"),
            file_entry("first.mp3", "first"),
            file_entry("second.webm", "second"),
        ]
        files = self.cloud.list_files()
        self.assertEqual([item["name"] for item in files], ["first.mp3", "second.webm"])
        identifier = self.cloud.import_private(files[1]["resource_id"])
        self.cloud.receive(identifier, self.data / identifier)
        self.assertEqual(self.cloud.transfer_calls, [
            (DOWNLOAD, "OAuth fixture-token", None), (STORAGE, None, None),
        ])
        self.assertNotIn("path", files[1])

    def test_download_resumes_partial_after_connection_drop(self):
        identifier = self.cloud.import_public(LINK)
        directory = self.data / identifier
        self.cloud.interrupt_once = True
        with self.assertRaises(CloudError) as raised:
            self.cloud.receive(identifier, directory)
        self.assertEqual(raised.exception.code, "unavailable")
        partial = directory / "source.cloud.part"
        self.assertEqual(partial.read_bytes(), BODY[:PARTIAL_SIZE])

        received = self.cloud.receive(identifier, directory)
        self.assertTrue(received)
        self.assertEqual((directory / "source").read_bytes(), BODY)
        self.assertFalse(partial.exists())
        self.assertEqual(self.cloud.transfer_calls[-2:], [
            (DOWNLOAD, None, f"bytes={PARTIAL_SIZE}-"),
            (STORAGE, None, f"bytes={PARTIAL_SIZE}-"),
        ])

    def test_resume_without_checksum_restarts_from_zero(self):
        identifier = self.cloud.import_public(LINK)
        with closing(self.cloud._connect()) as db, db:
            db.execute("UPDATE cloud_imports SET sha256=NULL, md5=NULL WHERE recording=?", (identifier,))
        info = self.cloud._receiving(identifier)
        directory = self.data / identifier
        directory.mkdir()
        partial = directory / "source.cloud.part"
        partial.write_bytes(BODY[:PARTIAL_SIZE])
        self.cloud._download(identifier, DOWNLOAD, partial, info)
        self.assertEqual([call[2] for call in self.cloud.transfer_calls if call[0] == STORAGE], [None])
        self.assertEqual(partial.read_bytes(), BODY)

    def test_range_rejection_and_bad_content_range_restart_from_zero(self):
        for status, invalid in ((416, False), (206, True)):
            with self.subTest(status=status, invalid=invalid):
                self.cloud.transfer_calls.clear()
                self.cloud.range_status = status
                self.cloud.invalid_range = invalid
                identifier = self.cloud.import_public(LINK)
                directory = self.data / identifier
                directory.mkdir()
                partial = directory / "source.cloud.part"
                partial.write_bytes(BODY[:PARTIAL_SIZE])
                self.cloud._download(identifier, DOWNLOAD, partial, self.cloud._receiving(identifier))
                ranges = [call[2] for call in self.cloud.transfer_calls if call[0] == STORAGE]
                self.assertEqual(ranges, [f"bytes={PARTIAL_SIZE}-", None])
                self.assertEqual(partial.read_bytes(), BODY)
                self.cloud.range_status = 206
                self.cloud.invalid_range = False

    def test_range_ignored_with_200_replaces_partial(self):
        identifier = self.cloud.import_public(LINK)
        directory = self.data / identifier
        directory.mkdir()
        partial = directory / "source.cloud.part"
        partial.write_bytes(BODY[:PARTIAL_SIZE])
        self.cloud.range_status = 200
        self.cloud._download(identifier, DOWNLOAD, partial, self.cloud._receiving(identifier))
        self.assertEqual(partial.read_bytes(), BODY)

    def test_redirect_to_unexpected_host_aborts_before_request(self):
        identifier = self.cloud.import_public(LINK)
        self.cloud.redirect = "https://external.invalid/unexpected"
        with self.assertRaises(CloudError):
            self.cloud.receive(identifier, self.data / identifier)
        self.assertEqual(self.cloud.transfer_calls, [(DOWNLOAD, None, None)])
        self.assertEqual(list((self.data / identifier).iterdir()), [])

    def test_scanner_first_baseline_toggles_and_no_repeat_after_delete(self):
        self.cloud.files = [file_entry("old.mp3", "old")]
        self.cloud.set_scan(True)
        self.cloud.tick_scanner(now=100)
        self.cloud.set_scan(False)
        self.cloud.files.append(file_entry("new.mp4", "new"))
        self.cloud.tick_scanner(now=110)
        self.cloud.set_scan(True)
        self.cloud.tick_scanner(now=120)
        self.assertEqual(self.recordings.list(), [])
        self.cloud.tick_scanner(now=130)
        recorded, = self.recordings.list()
        self.assertEqual(recorded["filename"], "new.mp4")
        self.assertEqual(self.cloud.scan_state()["actual_interval"], 10)
        self.recordings.delete(recorded["id"])
        self.cloud.files[-1] = file_entry("renamed.mp4", "new")
        self.cloud.tick_scanner(now=140)
        self.cloud.tick_scanner(now=150)
        self.assertEqual(self.recordings.list(), [])
        with closing(self.recordings.connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM source_ledger").fetchone()[0], 2)

    def test_scanner_backoff_and_oauth_suspension_are_visible(self):
        self.cloud.set_scan(True)
        self.cloud.api_failure = 429
        self.cloud.tick_scanner(now=100)
        state = self.cloud.scan_state()
        self.assertEqual(state["next_scan_at"], 280)
        self.assertTrue(state["error"])
        self.cloud.api_failure = 401
        self.cloud.tick_scanner(now=150)
        self.assertFalse(self.cloud.scan_state()["suspended"])
        self.cloud.tick_scanner(now=280)
        self.assertTrue(self.cloud.scan_state()["suspended"])
        self.assertIsNone(self.cloud.scan_state()["next_scan_at"])
