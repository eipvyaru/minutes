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

    def test_reanalysis_action_is_rendered_even_before_transcript_metadata_refresh(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        from minutes.transcripts import Transcripts
        import re
        import sqlite3
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                csrf = re.search(r'const csrf="([^"]+)"', client.get("/").text).group(1)
                identifier = client.post("/api/v1/uploads", json={"filename": "ready.mp3", "size": 1},
                                         headers={"X-CSRF-Token": csrf}).json()["id"]
                page = client.get("/").text
                self.assertIn(f'data-reanalyze="{identifier}"', page)
                self.assertIn('aria-disabled="true"', page)
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    db.execute("UPDATE recordings SET segment_count=1,status='COMPLETED' WHERE id=?", (identifier,))
                    Transcripts.save(db, identifier, 0, "Стенограмма сохранена.")
                page = client.get("/").text
                action = re.search(rf'<button[^>]*data-reanalyze="{identifier}"[^>]*>', page).group(0)
                self.assertNotIn("disabled", action)

    def test_cloud_retry_reports_saved_download_percent_and_next_check(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        import sqlite3
        import time
        import re
        from uuid import uuid4
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                identifier = uuid4().hex
                now = time.time()
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    db.execute("INSERT INTO recordings(id,filename,created,expires,status) VALUES(?,?,?,?,?)",
                               (identifier, "cloud.mp3", now, now + 3600, "FAILED_RETRYABLE"))
                    db.execute("UPDATE recordings SET error=? WHERE id=?",
                               ("Яндекс Диск временно недоступен.", identifier))
                    db.execute("INSERT INTO cloud_imports VALUES(?,?,?,?,?,?,?,?)",
                               (identifier, "public", "https://disk.yandex.ru/d/example", None, "resource", 100, None, None))
                    db.execute("INSERT INTO jobs(job_key,stage,state,available_at) VALUES(?,?,?,?)",
                               (identifier + ":initial", "cloud", "pending", now + 40))
                directory = Path(folder) / identifier
                directory.mkdir()
                (directory / "source.cloud.part").write_bytes(b"x" * 40)
                row = next(item for item in client.get("/api/v1/recordings").json() if item["id"] == identifier)
                waiting_page = client.get("/").text
                self.assertIn("Яндекс Диск временно недоступен.", waiting_page)
            self.assertEqual(row["progress_percent"], 40)
            self.assertGreater(row["retry_in_seconds"], 0)
            self.assertLessEqual(row["retry_in_seconds"], 40)
            with sqlite3.connect(Path(folder) / "minutes.db") as db:
                db.execute("UPDATE jobs SET state='running' WHERE job_key=?", (identifier + ":initial",))
            with TestClient(app) as client:
                uploading_page = client.get("/").text
            card = re.search(rf'<article data-recording="{identifier}">(.*?)</article>',
                             uploading_page, re.S).group(1)
            self.assertRegex(card, r'<p class="error" hidden>Яндекс Диск временно недоступен\.</p>')

    def test_reanalysis_remains_available_after_source_ttl_without_changing_txt(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        from minutes.transcripts import Transcripts
        import re
        import sqlite3
        import time
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                csrf = re.search(r'const csrf="([^"]+)"', client.get("/").text).group(1)
                headers = {"X-CSRF-Token": csrf}
                identifier = client.post("/api/v1/uploads", json={"filename": "ttl.mp3", "size": 1}, headers=headers).json()["id"]
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    db.execute("UPDATE recordings SET segment_count=1,expires=?,status='COMPLETED' WHERE id=?",
                               (time.time() - 1, identifier))
                    Transcripts.save(db, identifier, 0, "Решили обсудить план завтра.")
                url = f"/api/v1/recordings/{identifier}/transcript"
                before = client.get(url).content
                self.assertEqual(client.post(f"/api/v1/recordings/{identifier}/reanalyze",
                                             json={"instruction": "план"}, headers=headers).status_code, 202)
                self.assertEqual(client.get(url).content, before)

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
                import sqlite3
                with sqlite3.connect(Path(folder) / "minutes.db") as db:
                    self.assertEqual(db.execute(
                        "SELECT state FROM jobs WHERE job_key=?", (identifier + ":initial",),
                    ).fetchone()[0], "cancelled")
                    self.assertEqual(db.execute(
                        "SELECT deleted FROM recordings WHERE id=?", (identifier,),
                    ).fetchone()[0], 1)

    def test_recording_upload_size_limit_is_per_file(self):
        from fastapi.testclient import TestClient
        from minutes.main import create_app
        import re
        with tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"]) as folder:
            with patch.dict(os.environ, {"MINUTES_DATA_DIR": folder}):
                app = create_app()
            with TestClient(app) as client:
                csrf = re.search(r'const csrf="([^"]+)"', client.get("/").text).group(1)
                headers = {"X-CSRF-Token": csrf}
                started = client.post("/api/v1/uploads", json={
                    "filename": "maximum.mp3", "size": 2_000_000_000,
                }, headers=headers)
                self.assertEqual(started.status_code, 201)
                rejected = client.post("/api/v1/uploads", json={
                    "filename": "too-large.mp3", "size": 2_000_000_001,
                }, headers=headers)
                self.assertEqual(rejected.status_code, 422)
                self.assertEqual(client.delete(
                    f"/api/v1/recordings/{started.json()['id']}", headers=headers,
                ).status_code, 204)
