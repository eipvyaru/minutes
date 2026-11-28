import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
import hashlib


class WebTests(unittest.TestCase):
    def test_parallel_chunks_cannot_append_at_same_offset(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        import re
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                csrf = re.search(r'const csrf="([^"]+)"', client.get("/").text).group(1)
                identifier = client.post("/api/v1/uploads", json={"filename": "parallel.mp3", "size": 6},
                                         headers={"X-CSRF-Token": csrf}).json()["id"]
                def send(payload):
                    return client.patch(f"/api/v1/uploads/{identifier}", content=payload,
                                        headers={"X-CSRF-Token": csrf, "Upload-Offset": "0"}).status_code
                with ThreadPoolExecutor(max_workers=2) as pool:
                    statuses = list(pool.map(send, (b"abc", b"def")))
                self.assertEqual(sorted(statuses), [200, 409])
                self.assertEqual((Path(folder) / identifier / "source.part").stat().st_size, 3)

    def test_resumable_upload_and_status_page(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        import re
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                page = client.get("/").text
                self.assertIn("showMinutes", page)
                csrf = re.search(r'const csrf="([^"]+)"', page).group(1)
                headers = {"X-CSRF-Token": csrf}
                started = client.post("/api/v1/uploads", json={"filename": "meeting.mp4", "size": 6}, headers=headers)
                self.assertEqual(started.status_code, 201)
                identifier = started.json()["id"]
                self.assertEqual(client.patch(f"/api/v1/uploads/{identifier}", content=b"abc", headers={**headers, "Upload-Offset": "0"}).json()["offset"], 3)
                self.assertEqual(client.patch(f"/api/v1/uploads/{identifier}", content=b"def", headers={**headers, "Upload-Offset": "0"}).status_code, 409)
                self.assertEqual(client.patch(f"/api/v1/uploads/{identifier}", content=b"def", headers={**headers, "Upload-Offset": "3"}).json()["offset"], 6)
                tree = hashlib.sha256(hashlib.sha256(b"abcdef").digest()).hexdigest()
                self.assertEqual(client.post(f"/api/v1/uploads/{identifier}/complete", json={"size": 6, "tree_sha256": "bad"}, headers=headers).status_code, 422)
                self.assertEqual(client.post(f"/api/v1/uploads/{identifier}/complete", json={"size": 6, "tree_sha256": tree}, headers=headers).status_code, 202)
                self.assertEqual((Path(folder) / identifier / "source").read_bytes(), b"abcdef")

    def test_reanalysis_jobs_receive_distinct_keys(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        import re
        import sqlite3
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                csrf = re.search(r'const csrf="([^"]+)"', client.get("/").text).group(1)
                headers = {"X-CSRF-Token": csrf}
                identifier = client.post("/api/v1/uploads", json={"filename": "a.mp3", "size": 1}, headers=headers).json()["id"]
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    db.execute("UPDATE recordings SET segment_count=1 WHERE id=?", (identifier,))
                    from minutes.transcripts import Transcripts
                    Transcripts.save(db, identifier, 0, "тест")
                url = f"/api/v1/recordings/{identifier}/reanalyze"
                self.assertEqual(client.post(url, json={"instruction": "тема"}, headers=headers).status_code, 202)
                self.assertEqual(client.post(url, json={"instruction": "тема"}, headers=headers).status_code, 409)
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    first = db.execute("SELECT job_key FROM jobs WHERE job_key LIKE ?", (identifier + ':reanalysis:%',)).fetchone()[0]
                    db.execute("UPDATE jobs SET state='done' WHERE job_key=?", (first,))
                self.assertEqual(client.post(url, json={"instruction": "новая тема"}, headers=headers).status_code, 202)
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    keys = [row[0] for row in db.execute("SELECT job_key FROM jobs WHERE job_key LIKE ?", (identifier + ':reanalysis:%',))]
                self.assertEqual(len(keys), 2)

    def test_upload_csrf_and_pending_transcript(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                self.assertEqual(client.get("/readyz").status_code, 200)
                self.assertEqual(client.post("/api/v1/recordings/upload", content=b"x").status_code, 403)
                page = client.get("/").text
                import re
                csrf = re.search(r'const csrf="([^"]+)"', page).group(1)
                response = client.post("/api/v1/recordings/upload", content=b"synthetic",
                                       headers={"X-CSRF-Token": csrf, "X-Filename": "fixture.mp3"})
                self.assertEqual(response.status_code, 202)
                self.assertIn("Ожидает обработки", client.get("/").text)
                identifier = response.json()["id"]
                self.assertEqual(client.get(f"/api/v1/recordings/{identifier}/transcript").status_code, 404)
                self.assertEqual(client.delete(f"/api/v1/recordings/{identifier}",
                                               headers={"X-CSRF-Token": csrf}).status_code, 204)
                self.assertFalse((Path(folder) / identifier).exists())
