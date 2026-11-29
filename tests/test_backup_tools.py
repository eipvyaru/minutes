from datetime import datetime, timedelta, timezone
from contextlib import closing
import importlib.util
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "backup_tools", Path(__file__).parents[1] / "deploy" / "scripts" / "backup_tools.py")
backup_tools = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(backup_tools)


class BackupToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["MINUTES_TEST_TMP"])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @staticmethod
    def database(path, recordings):
        db = sqlite3.connect(path)
        try:
            db.executescript("""
                CREATE TABLE recordings (id TEXT PRIMARY KEY, filename TEXT, status TEXT,
                    deleted INTEGER, instruction TEXT, minutes_json TEXT, document TEXT,
                    pending_instruction TEXT, error TEXT);
                CREATE TABLE jobs (id INTEGER PRIMARY KEY, job_key TEXT UNIQUE, stage TEXT, state TEXT,
                    failures INTEGER, expired_claims INTEGER, available_at REAL, lease TEXT, lease_until REAL);
                CREATE TABLE cleanup_jobs (recording TEXT PRIMARY KEY, media_job TEXT);
                CREATE TABLE transcript_segments (recording TEXT, body TEXT);
                CREATE TABLE cloud_imports (recording TEXT PRIMARY KEY, kind TEXT, locator TEXT,
                    account TEXT, resource TEXT, size INTEGER, sha256 TEXT, md5 TEXT);
                CREATE TABLE paid_authorizations (id TEXT PRIMARY KEY, scope TEXT, decision TEXT);
                CREATE TABLE paid_attempts (id TEXT PRIMARY KEY, authorization TEXT, actual INTEGER, request_id TEXT);
                CREATE TABLE scan_accounts (account TEXT PRIMARY KEY, initialized INTEGER);
                CREATE TABLE source_ledger (account TEXT, resource TEXT, fingerprint TEXT,
                    observations INTEGER, handled INTEGER, PRIMARY KEY(account,resource));
                CREATE TABLE cloud_scan (id INTEGER PRIMARY KEY, enabled INTEGER, generation INTEGER);
            """)
            db.executemany("INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?)", recordings)
            db.commit()
        finally:
            db.close()

    def test_prune_removes_only_named_expired_backups_and_keeps_recent(self):
        root = self.root / "backups"
        root.mkdir()
        now = datetime(2026, 11, 29, tzinfo=timezone.utc)
        old = (now - timedelta(days=8)).strftime("%Y%m%dT%H%M%SZ") + "-" + "a" * 40
        recent = (now - timedelta(days=2)).strftime("%Y%m%dT%H%M%SZ") + "-none"
        (root / old).mkdir()
        (root / recent).mkdir()
        (root / "manual-notes").mkdir()
        removed = backup_tools.prune(root, now=now)
        self.assertEqual([item.name for item in removed], [old])
        self.assertTrue((root / recent).exists())
        self.assertTrue((root / "manual-notes").exists())

    def test_restore_reapplies_tombstones_and_does_not_restore_deleted_documents(self):
        deleted, kept = "a" * 32, "b" * 32
        backup = self.root / ("20261128T100000Z-" + "c" * 40)
        backup.mkdir()
        self.database(backup / "minutes.db", [
            (deleted, "deleted.mp4", "COMPLETED", 0, "secret", "{}", "minutes-1.docx", None, None),
            (kept, "kept.mp4", "RECEIVING", 0, "", None, None, None, None),
            ("e" * 32, "local.mp4", "TRANSCRIBING", 0, "", None, None, None, None),
            ("c" * 32, "partial.mp4", "RECEIVING", 0, "", None, None, None, None),
        ])
        self.database(self.root / "current.db", [
            (deleted, "", "DELETED", 1, "", None, None, None, None),
            (kept, "kept.mp4", "RECEIVED", 0, "", None, None, None, None),
            ("f" * 32, "new.mp4", "RECEIVING", 0, "", None, None, None, None),
            ("c" * 32, "partial.mp4", "RECEIVING", 0, "", None, None, None, None),
        ])
        with closing(sqlite3.connect(backup / "minutes.db")) as db:
            db.execute("INSERT INTO jobs VALUES (1,?, 'cloud','pending',0,0,0,NULL,NULL)", (kept + ":initial",))
            db.execute("INSERT INTO jobs VALUES (2,?, 'asr-3','pending',0,0,0,NULL,NULL)", ("e" * 32 + ":initial",))
            db.execute("INSERT INTO cloud_imports VALUES (?,?,?,?,?,?,?,?)",
                       (kept, "private", "/minutes/kept.mp4", "account", "resource-kept", 20, None, None))
            db.commit()
        with closing(sqlite3.connect(self.root / "current.db")) as db:
            db.execute("INSERT INTO jobs VALUES (1,?, 'media','pending',0,0,0,NULL,NULL)", (kept + ":initial",))
            db.execute("INSERT INTO jobs VALUES (2,?, 'cloud','running',1,0,0,'lease',1)", ("f" * 32 + ":initial",))
            db.execute("INSERT INTO cloud_imports VALUES (?,?,?,?,?,?,?,?)",
                       ("f" * 32, "private", "/minutes/new.mp4", "account", "resource-new", 30, None, None))
            db.execute("INSERT INTO cleanup_jobs VALUES (?,?)", (deleted, "media-job"))
            db.execute("INSERT INTO paid_authorizations VALUES ('current-auth','INTERACTIVE','owner-approved')")
            db.execute("INSERT INTO paid_attempts VALUES ('current-attempt','current-auth',NULL,'req-current')")
            db.execute("INSERT INTO scan_accounts VALUES ('yandex-account',1)")
            db.execute("INSERT INTO source_ledger VALUES ('yandex-account','resource-current','fingerprint',1,1)")
            db.execute("INSERT INTO cloud_scan VALUES (1,1,9)")
            db.commit()
        with closing(sqlite3.connect(backup / "minutes.db")) as db:
            db.execute("INSERT INTO paid_authorizations VALUES ('old-auth','INTERACTIVE','old')")
            db.execute("INSERT INTO paid_attempts VALUES ('old-attempt','old-auth',10,'req-old')")
            db.execute("INSERT INTO scan_accounts VALUES ('yandex-account',1)")
            db.execute("INSERT INTO source_ledger VALUES ('yandex-account','resource-old','old-fingerprint',2,0)")
            db.execute("INSERT INTO cloud_scan VALUES (1,0,2)")
            db.commit()
        (backup / deleted).mkdir()
        (backup / deleted / "minutes-1.docx").write_bytes(b"old doc")
        (backup / kept).mkdir()
        (backup / kept / "minutes-2.docx").write_bytes(b"kept doc")
        output = backup_tools.prepare_restore(backup, self.root / "current.db", self.root / "prepared")
        with closing(sqlite3.connect(output / "minutes.db")) as db:
            restored = db.execute("SELECT deleted,status,filename,document FROM recordings WHERE id=?",
                                  (deleted,)).fetchone()
            cleanup = db.execute("SELECT recording,media_job FROM cleanup_jobs").fetchone()
            auth = db.execute("SELECT id,decision FROM paid_authorizations").fetchone()
            attempt = db.execute("SELECT id,actual FROM paid_attempts").fetchone()
            source = db.execute("SELECT resource,handled FROM source_ledger").fetchone()
            scan = db.execute("SELECT enabled,generation FROM cloud_scan").fetchone()
            imports = db.execute("SELECT recording,resource FROM cloud_imports").fetchall()
            cloud_jobs = db.execute("SELECT job_key,state FROM jobs WHERE stage='cloud' ORDER BY job_key").fetchall()
            local_job = db.execute("SELECT state FROM jobs WHERE job_key=?", ("e" * 32 + ":initial",)).fetchone()
            local_recording = db.execute("SELECT status,error FROM recordings WHERE id=?", ("e" * 32,)).fetchone()
            interrupted_upload = db.execute("SELECT status,error FROM recordings WHERE id=?", ("c" * 32,)).fetchone()
        self.assertEqual(restored, (1, "DELETED", "", None))
        self.assertEqual(cleanup, (deleted, "media-job"))
        self.assertEqual(auth, ("current-auth", "owner-approved"))
        self.assertEqual(attempt, ("current-attempt", None))
        self.assertEqual(source, ("resource-current", 1))
        self.assertEqual(scan, (1, 9))
        self.assertEqual(imports, [(kept, "resource-kept"), ("f" * 32, "resource-new")])
        self.assertEqual(cloud_jobs, [(kept + ":initial", "pending"),
                                      ("f" * 32 + ":initial", "pending")])
        self.assertEqual(local_job, ("failed",))
        self.assertEqual(local_recording[0], "FAILED")
        self.assertIn("отсутствует в резервной копии", local_recording[1])
        self.assertEqual(interrupted_upload[0], "FAILED")
        self.assertIn("Загрузка прервана восстановлением", interrupted_upload[1])
        self.assertFalse((output / "recordings" / deleted).exists())
        self.assertEqual((output / "recordings" / kept / "minutes-2.docx").read_bytes(), b"kept doc")
        data_root = self.root / "data"
        data_root.mkdir()
        (data_root / deleted).mkdir()
        (data_root / deleted / "source").write_bytes(b"deleted media")
        (data_root / ("f" * 32)).mkdir()
        (data_root / ("f" * 32) / "source").write_bytes(b"post-backup source")
        (data_root / ("c" * 32)).mkdir()
        (data_root / ("c" * 32) / "source.part").write_bytes(b"unfinished upload")
        (data_root / ("c" * 32) / "expected-size").write_text("100", encoding="ascii")
        (data_root / ("9" * 32)).mkdir()
        (data_root / ("9" * 32) / "source").write_bytes(b"orphan source")
        current_db = self.root / "current.db"
        original_replace = os.replace

        def fail_database_swap(source, destination):
            if Path(destination) == current_db:
                raise OSError("injected database activation failure")
            return original_replace(source, destination)

        with patch.object(backup_tools.os, "replace", side_effect=fail_database_swap):
            with self.assertRaisesRegex(OSError, "injected database activation failure"):
                backup_tools.apply_prepared(output, current_db, data_root)
        self.assertEqual((data_root / deleted / "source").read_bytes(), b"deleted media")
        self.assertEqual((data_root / ("f" * 32) / "source").read_bytes(), b"post-backup source")
        self.assertEqual((data_root / ("9" * 32) / "source").read_bytes(), b"orphan source")
        with closing(sqlite3.connect(current_db)) as db:
            self.assertEqual(db.execute("SELECT deleted FROM recordings WHERE id=?", (deleted,)).fetchone(), (1,))

        backup_tools.apply_prepared(output, current_db, data_root)
        self.assertFalse((data_root / deleted).exists())
        self.assertFalse((data_root / ("9" * 32)).exists())
        self.assertEqual((data_root / ("f" * 32) / "source").read_bytes(), b"post-backup source")
        self.assertFalse((data_root / ("c" * 32) / "source.part").exists())
        self.assertFalse((data_root / ("c" * 32) / "expected-size").exists())
        self.assertEqual((data_root / kept / "minutes-2.docx").read_bytes(), b"kept doc")
        with closing(sqlite3.connect(current_db)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
            applied = db.execute("SELECT deleted FROM recordings WHERE id=?", (deleted,)).fetchone()
        self.assertEqual(applied, (1,))
        self.assertTrue(os.access(data_root / kept / "minutes-2.docx", os.R_OK))
        if os.name == "posix":
            self.assertEqual(current_db.stat().st_uid, os.getuid())
            self.assertEqual((data_root / kept).stat().st_uid, os.getuid())

    def test_restore_refuses_symlinked_documents(self):
        identifier = "d" * 32
        backup = self.root / ("20261128T100000Z-" + "e" * 40)
        backup.mkdir()
        self.database(backup / "minutes.db", [(identifier, "ok", "COMPLETED", 0, "", "{}", None, None, None)])
        self.database(self.root / "current.db", [])
        (backup / identifier).mkdir()
        external = self.root / "outside"
        external.write_text("not a document")
        try:
            (backup / identifier / "minutes-3.docx").symlink_to(external)
        except OSError as error:
            self.skipTest(f"symlink creation unavailable: {error}")
        with self.assertRaisesRegex(ValueError, "unexpected backup document"):
            backup_tools.prepare_restore(backup, self.root / "current.db", self.root / "prepared")

    def test_restore_quiescence_fails_closed_on_transitional_systemd_state(self):
        activating = subprocess.CompletedProcess([], 3, stdout="activating\n", stderr="")
        with patch.object(backup_tools.subprocess, "run", return_value=activating):
            with self.assertRaisesRegex(SystemExit, "explicitly inactive"):
                backup_tools._require_inactive()

    def test_restore_quiescence_requires_both_units_explicitly_inactive(self):
        inactive = subprocess.CompletedProcess([], 3, stdout="inactive\n", stderr="")
        with patch.object(backup_tools.subprocess, "run", return_value=inactive) as run:
            backup_tools._require_inactive()
        self.assertEqual(run.call_count, 2)

    def test_restore_keeps_originals_if_database_swap_and_rollback_both_fail(self):
        identifier = "a" * 32
        backup = self.root / ("20261128T100000Z-" + "b" * 40)
        backup.mkdir()
        self.database(backup / "minutes.db", [(identifier, "file.mp4", "COMPLETED", 0,
                                                "", "{}", "minutes-1.docx", None, None)])
        self.database(self.root / "current.db", [(identifier, "file.mp4", "COMPLETED", 0,
                                                   "", "{}", None, None, None)])
        (backup / identifier).mkdir()
        (backup / identifier / "minutes-1.docx").write_bytes(b"backup document")
        output = backup_tools.prepare_restore(backup, self.root / "current.db", self.root / "prepared")
        data_root = self.root / "data"
        data_root.mkdir()
        (data_root / identifier).mkdir()
        (data_root / identifier / "source").write_bytes(b"original media")
        current_db = self.root / "current.db"
        original_replace = os.replace

        def fail_commit_and_rollback(source, destination):
            source, destination = Path(source), Path(destination)
            if destination == current_db or source.parent.name == "old-recordings":
                raise OSError("injected swap failure")
            return original_replace(source, destination)

        with patch.object(backup_tools.os, "replace", side_effect=fail_commit_and_rollback):
            with self.assertRaisesRegex(RuntimeError, "recovery originals retained at") as error:
                backup_tools.apply_prepared(output, current_db, data_root)
        recovery = Path(str(error.exception).split(" at ", 1)[1])
        self.assertTrue((recovery / "old-recordings" / identifier / "source").is_file())
        self.assertEqual((recovery / "old-recordings" / identifier / "source").read_bytes(), b"original media")


class MediaContractTests(unittest.TestCase):
    def test_live_probe_requires_all_worker_routes_including_idempotency_delete(self):
        verify_path = Path(__file__).parents[1] / "deploy" / "scripts" / "verify_media_contract.py"
        spec = importlib.util.spec_from_file_location("verify_media_contract", verify_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        checks = Mock(side_effect=[(405, "POST"), (401, ""), (401, ""), (401, ""), (401, "")])
        self.assertTrue(module.live_compatible("http://media", checks))
        self.assertEqual([call.args[1:] for call in checks.call_args_list], [
            ("/v1/media/jobs", "OPTIONS"),
            ("/v1/media/jobs/dz07-contract-probe", "GET"),
            ("/v1/media/jobs/dz07-contract-probe", "DELETE"),
            ("/v1/media/jobs/dz07-contract-probe/segments/0", "GET"),
            ("/v1/media/jobs/idempotency/dz07-contract-probe", "DELETE"),
        ])

    def test_rejects_legacy_media_without_by_key_delete(self):
        verify_path = Path(__file__).parents[1] / "deploy" / "scripts" / "verify_media_contract.py"
        spec = importlib.util.spec_from_file_location("verify_media_contract", verify_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        checks = Mock(side_effect=[(405, "POST"), (401, ""), (401, ""), (401, ""), (404, "")])
        self.assertFalse(module.live_compatible("http://media", checks))
