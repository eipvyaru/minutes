#!/usr/bin/env python3
"""Retention and tombstone-aware offline preparation for Minutes backups."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
from uuid import uuid4

BACKUP_NAME = re.compile(r"^(\d{8}T\d{6}Z)-(none|[0-9a-f]{40})$")
RECORDING_ID = re.compile(r"^[0-9a-f]{32}$")
DOCUMENT = re.compile(r"^minutes-[0-9]+\.docx$")
AUTHORITATIVE_TABLES = (
    "paid_authorizations", "paid_attempts", "scan_accounts", "source_ledger",
    "cloud_scan",
)


def prune(root: Path, *, keep_days: int = 7, now: datetime | None = None) -> list[Path]:
    if keep_days < 1:
        raise ValueError("keep_days must be at least one")
    if root.is_symlink():
        raise ValueError("backup root must not be a symlink")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("backup root is not a directory")
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=keep_days)
    removed = []
    for entry in root.iterdir():
        match = BACKUP_NAME.fullmatch(entry.name)
        if not match or entry.is_symlink() or not entry.is_dir():
            continue
        created = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        if created >= cutoff:
            continue
        # Refuse surprising contents before recursive deletion.
        for path in entry.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"symlink in backup: {path}")
        shutil.rmtree(entry)
        removed.append(entry)
    return removed


def _merge_tombstones(restored_db: Path, current_db: Path) -> set[str]:
    restored = sqlite3.connect(restored_db)
    current = sqlite3.connect(f"file:{current_db}?mode=ro", uri=True)
    try:
        restored.row_factory = sqlite3.Row
        current.row_factory = sqlite3.Row
        if not restored.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recordings'").fetchone():
            raise ValueError("backup database has no recordings table")
        if not current.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='recordings'").fetchone():
            raise ValueError("current database has no recordings table")
        restored_columns = {row[1] for row in restored.execute("PRAGMA table_info(recordings)")}
        current_columns = {row[1] for row in current.execute("PRAGMA table_info(recordings)")}
        if not {"id", "deleted"} <= restored_columns or not {"id", "deleted"} <= current_columns:
            raise ValueError("recordings table is missing tombstone columns")
        restored.execute("BEGIN IMMEDIATE")
        # These ledgers are current authority: rolling them back can erase paid
        # usage/unknown charges or requeue already handled cloud resources.
        for table in AUTHORITATIVE_TABLES:
            current_exists = current.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            restored_exists = restored.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not current_exists or not restored_exists:
                raise ValueError(f"authoritative ledger is missing: {table}")
            current_cols = [row[1] for row in current.execute(f'PRAGMA table_info("{table}")')]
            restored_cols = [row[1] for row in restored.execute(f'PRAGMA table_info("{table}")')]
            if current_cols != restored_cols:
                raise ValueError(f"authoritative ledger schema differs: {table}")
            rows = current.execute(f'SELECT * FROM "{table}"').fetchall()
            restored.execute(f'DELETE FROM "{table}"')
            placeholders = ",".join("?" for _ in current_cols)
            restored.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows)
        _reconcile_pending_cloud_jobs(restored, current)
        common = sorted(restored_columns & current_columns)
        ids = set()
        for tombstone in current.execute("SELECT * FROM recordings WHERE deleted=1"):
            identifier = tombstone["id"]
            if not RECORDING_ID.fullmatch(identifier):
                raise ValueError("invalid recording id in tombstone database")
            ids.add(identifier)
            values = dict(tombstone)
            values.update(deleted=1, status="DELETED", filename="", instruction="",
                          minutes_json=None, document=None, pending_instruction=None)
            names = ",".join(f'"{column}"' for column in common)
            placeholders = ",".join("?" for _ in common)
            restored.execute(
                f"INSERT INTO recordings ({names}) VALUES ({placeholders}) "
                "ON CONFLICT(id) DO UPDATE SET "
                + ",".join(f'"{column}"=excluded."{column}"' for column in common if column != "id"),
                [values[column] for column in common],
            )
            if restored.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone():
                restored.execute("UPDATE jobs SET state='cancelled',lease=NULL,lease_until=NULL WHERE job_key LIKE ?",
                                 (identifier + ":%",))
            if restored.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cleanup_jobs'").fetchone():
                cleanup = current.execute(
                    "SELECT recording,media_job FROM cleanup_jobs WHERE recording=?", (identifier,)
                ).fetchone()
                if cleanup:
                    restored.execute("""
                        INSERT INTO cleanup_jobs(recording,media_job) VALUES(?,?)
                        ON CONFLICT(recording) DO UPDATE SET media_job=excluded.media_job
                    """, tuple(cleanup))
            for table in ("transcript_segments", "cloud_imports"):
                if restored.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    restored.execute(f'DELETE FROM "{table}" WHERE recording=?', (identifier,))
        restored.commit()
        return ids
    except Exception:
        restored.rollback()
        raise
    finally:
        current.close()
        restored.close()


def _reconcile_pending_cloud_jobs(restored: sqlite3.Connection, current: sqlite3.Connection) -> None:
    """Keep cloud-import payloads paired with pending recording/job rows."""
    for table in ("jobs", "cloud_imports"):
        for connection, label in ((restored, "restore"), (current, "current")):
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                raise ValueError(f"{label} database is missing {table}")
        current_columns = [row[1] for row in current.execute(f'PRAGMA table_info("{table}")')]
        restored_columns = [row[1] for row in restored.execute(f'PRAGMA table_info("{table}")')]
        if current_columns != restored_columns:
            raise ValueError(f"{table} schema differs")
    recording_columns = [row[1] for row in current.execute("PRAGMA table_info(recordings)")]
    if recording_columns != [row[1] for row in restored.execute("PRAGMA table_info(recordings)")]:
        raise ValueError("recordings schema differs")
    job_columns = [row[1] for row in restored.execute("PRAGMA table_info(jobs)")]
    import_columns = [row[1] for row in restored.execute("PRAGMA table_info(cloud_imports)")]
    if not {"job_key", "stage", "state"} <= set(job_columns) or "recording" not in import_columns:
        raise ValueError("cloud job schema is incomplete")

    pending = current.execute("""
        SELECT r.id FROM recordings AS r
        JOIN jobs AS j ON j.job_key=r.id || ':initial'
        JOIN cloud_imports AS c ON c.recording=r.id
        WHERE r.deleted=0 AND j.stage='cloud' AND j.state IN ('pending','running','failed')
    """).fetchall()
    for (identifier,) in pending:
        if not RECORDING_ID.fullmatch(identifier):
            raise ValueError("invalid recording id in pending cloud job")
        present = restored.execute("SELECT deleted FROM recordings WHERE id=?", (identifier,)).fetchone()
        if present and present[0]:
            continue
        if not present:
            source = current.execute("SELECT * FROM recordings WHERE id=?", (identifier,)).fetchone()
            columns = ",".join(f'"{column}"' for column in recording_columns)
            placeholders = ",".join("?" for _ in recording_columns)
            restored.execute(f"INSERT INTO recordings ({columns}) VALUES ({placeholders})", tuple(source))
        job = restored.execute("SELECT stage FROM jobs WHERE job_key=?", (identifier + ":initial",)).fetchone()
        if not job:
            source_job = current.execute("SELECT * FROM jobs WHERE job_key=?", (identifier + ":initial",)).fetchone()
            values = dict(zip(job_columns, source_job))
            values.update(state="pending", failures=0, expired_claims=0,
                          available_at=0, lease=None, lease_until=None)
            columns = [column for column in job_columns if column != "id"]
            names = ",".join(f'"{column}"' for column in columns)
            placeholders = ",".join("?" for _ in columns)
            restored.execute(f"INSERT INTO jobs ({names}) VALUES ({placeholders})",
                             [values[column] for column in columns])
        elif job[0] != "cloud":
            continue
        source_import = current.execute("SELECT * FROM cloud_imports WHERE recording=?", (identifier,)).fetchone()
        names = ",".join(f'"{column}"' for column in import_columns)
        placeholders = ",".join("?" for _ in import_columns)
        updates = ",".join(f'"{column}"=excluded."{column}"' for column in import_columns
                            if column != "recording")
        restored.execute(
            f"INSERT INTO cloud_imports ({names}) VALUES ({placeholders}) "
            f"ON CONFLICT(recording) DO UPDATE SET {updates}", tuple(source_import),
        )
    # Drop metadata for jobs absent from the restored queue snapshot.
    restored.execute("""
        DELETE FROM cloud_imports
        WHERE recording NOT IN (
            SELECT r.id FROM recordings AS r JOIN jobs AS j ON j.job_key=r.id || ':initial'
            WHERE r.deleted=0 AND j.stage='cloud' AND j.state IN ('pending','running','failed')
        )
    """)


def prepare_restore(backup: Path, current_db: Path, output: Path) -> Path:
    """Prepare an offline restore tree and reapply current deletion tombstones."""
    if backup.is_symlink() or current_db.is_symlink() or output.is_symlink():
        raise ValueError("backup, current database, and output must not be symlinks")
    backup = backup.resolve(strict=True)
    current_db = current_db.resolve(strict=True)
    output = output.resolve()
    if backup.is_symlink() or not backup.is_dir() or not BACKUP_NAME.fullmatch(backup.name):
        raise ValueError("invalid backup directory")
    if not (backup / "minutes.db").is_file() or (backup / "minutes.db").is_symlink():
        raise ValueError("backup database is missing or unsafe")
    if output.exists() or output.is_symlink():
        raise ValueError("restore output already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=output.parent))
    try:
        shutil.copy2(backup / "minutes.db", staging / "minutes.db")
        tombstones = _merge_tombstones(staging / "minutes.db", current_db)
        # Source media is deliberately excluded. Cloud imports can resume from
        # their durable locator, but locally uploaded files and Media segments
        # cannot, so fail those stages visibly instead of leaving stuck jobs.
        with closing(sqlite3.connect(staging / "minutes.db")) as db:
            db.execute("""
                UPDATE recordings SET status='FAILED',
                    error='Исходный медиафайл отсутствует в резервной копии; загрузите запись повторно.'
                WHERE deleted=0 AND id IN (
                    SELECT substr(job_key,1,32) FROM jobs
                    WHERE job_key LIKE '%:initial' AND stage NOT IN ('cloud','analysis')
                )
            """)
            db.execute("""
                UPDATE jobs SET state='failed',lease=NULL,lease_until=NULL
                WHERE job_key LIKE '%:initial' AND stage NOT IN ('cloud','analysis')
                    AND job_key IN (SELECT id || ':initial' FROM recordings WHERE status='FAILED')
            """)
            db.execute("""
                UPDATE recordings SET status='FAILED',
                    error='Загрузка прервана восстановлением; загрузите файл повторно.'
                WHERE deleted=0 AND status='RECEIVING' AND id NOT IN (
                    SELECT substr(job_key,1,32) FROM jobs
                    WHERE job_key LIKE '%:initial' AND stage='cloud'
                )
            """)
            db.commit()
        (staging / "recordings").mkdir(mode=0o700)
        for entry in backup.iterdir():
            if entry.name == "minutes.db":
                continue
            if not RECORDING_ID.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
                raise ValueError(f"unexpected backup entry: {entry.name}")
            if entry.name in tombstones:
                continue
            destination = staging / "recordings" / entry.name
            destination.mkdir(mode=0o700)
            for document in entry.iterdir():
                if document.is_symlink() or not document.is_file() or not DOCUMENT.fullmatch(document.name):
                    raise ValueError(f"unexpected backup document: {document.name}")
                shutil.copy2(document, destination / document.name)
        os.replace(staging, output)
        return output
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def snapshot_current(current_db: Path, data_root: Path, backup_root: Path) -> Path:
    """Capture the current database and live DOCX files before applying restore."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = hashlib.sha1(f"{stamp}:{os.getpid()}:{uuid4().hex}".encode()).hexdigest()
    destination = backup_root / f"{stamp}-{suffix}"
    destination.mkdir(mode=0o700)
    source = sqlite3.connect(f"file:{current_db}?mode=ro", uri=True)
    target = sqlite3.connect(destination / "minutes.db")
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    with closing(sqlite3.connect(f"file:{current_db}?mode=ro", uri=True)) as db:
        for identifier, document in db.execute("SELECT id,document FROM recordings WHERE deleted=0"):
            if not RECORDING_ID.fullmatch(identifier):
                raise ValueError("invalid recording id in current database")
            if not document:
                continue
            if not DOCUMENT.fullmatch(document):
                raise ValueError("invalid document name in current database")
            directory = data_root / identifier
            source_doc = directory / document
            if directory.is_symlink() or source_doc.is_symlink():
                raise ValueError("symlink in current recording data")
            if source_doc.is_file():
                (destination / identifier).mkdir(mode=0o700)
                shutil.copy2(source_doc, destination / identifier / document)
    return destination


def apply_prepared(prepared: Path, current_db: Path, data_root: Path) -> None:
    """Install prepared SQLite/DOCX state while writers are stopped."""
    if prepared.is_symlink() or current_db.is_symlink() or data_root.is_symlink():
        raise ValueError("restore paths must not be symlinks")
    prepared = prepared.resolve(strict=True)
    current_db = current_db.resolve(strict=True)
    data_root = data_root.resolve(strict=True)
    with closing(sqlite3.connect(f"file:{prepared / 'minutes.db'}?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("prepared database failed integrity check")
        restored_ids = {row[0] for row in db.execute("SELECT id FROM recordings WHERE deleted=0")}
        tombstones = {row[0] for row in db.execute("SELECT id FROM recordings WHERE deleted=1")}
    if not all(RECORDING_ID.fullmatch(identifier) for identifier in restored_ids | tombstones):
        raise ValueError("invalid recording id in prepared database")
    source_root = prepared / "recordings"
    source_docs = {}
    for entry in source_root.iterdir():
        if not RECORDING_ID.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            raise ValueError("invalid prepared recording directory")
        if entry.name not in restored_ids:
            raise ValueError("prepared DOCX belongs to an absent recording")
        source_docs[entry.name] = []
        for document in entry.iterdir():
            if document.is_symlink() or not document.is_file() or not DOCUMENT.fullmatch(document.name):
                raise ValueError("invalid prepared document")
            source_docs[entry.name].append(document)

    staging = data_root / (".restore-applying-" + uuid4().hex)
    final_db = current_db.with_name(current_db.name + ".restore-new")
    if final_db.exists() or final_db.is_symlink():
        raise ValueError("restore database staging path already exists")
    staging.mkdir(mode=0o700)
    moved: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    committed = False
    rollback_complete = True
    try:
        old_db_stat = current_db.stat()
        data_stat = data_root.stat()
        staged_db = staging / "minutes.db"
        shutil.copy2(prepared / "minutes.db", staged_db)
        if os.name == "posix":
            os.chown(staged_db, old_db_stat.st_uid, old_db_stat.st_gid)
            os.chmod(staged_db, old_db_stat.st_mode & 0o777)
        with closing(sqlite3.connect(f"file:{staged_db}?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("staged restore database failed integrity check")

        new_root = staging / "new-recordings"
        rollback_root = staging / "old-recordings"
        new_root.mkdir(mode=0o700)
        rollback_root.mkdir(mode=0o700)
        for identifier in restored_ids:
            destination = new_root / identifier
            destination.mkdir(mode=0o700)
            old_directory = data_root / identifier
            if old_directory.is_symlink():
                raise ValueError("symlink in target recording directory")
            owner = old_directory.stat() if old_directory.exists() and not old_directory.is_symlink() else data_stat
            if os.name == "posix":
                os.chown(destination, owner.st_uid, owner.st_gid)
                os.chmod(destination, owner.st_mode & 0o777 if owner.st_mode & 0o777 else 0o700)
            for document in source_docs.get(identifier, []):
                target = destination / document.name
                shutil.copy2(document, target)
                if os.name == "posix":
                    os.chown(target, owner.st_uid, owner.st_gid)
            # Preserve still-live upload/Range partials for IDs present in the
            # restore point; these are not part of the backup itself.
            if old_directory.is_dir():
                for name in ("source", "source.cloud.part"):
                    source_file = old_directory / name
                    if source_file.is_symlink():
                        raise ValueError("symlink in current recording data")
                    if source_file.is_file():
                        target = destination / name
                        shutil.copy2(source_file, target)
                        if os.name == "posix":
                            os.chown(target, owner.st_uid, owner.st_gid)
        old_directories = []
        for entry in data_root.iterdir():
            if RECORDING_ID.fullmatch(entry.name):
                if entry.is_symlink() or not entry.is_dir():
                    raise ValueError("unsafe recording path in current data directory")
                old_directories.append(entry)
        # Checkpoint and close the old WAL before any directory is switched.
        with closing(sqlite3.connect(current_db, timeout=10)) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.execute("PRAGMA journal_mode=DELETE").fetchone()
        for entry in old_directories:
            target = rollback_root / entry.name
            os.replace(entry, target)
            moved.append((target, entry))
        for entry in new_root.iterdir():
            target = data_root / entry.name
            os.replace(entry, target)
            placed.append(target)
        for suffix in ("-wal", "-shm"):
            Path(str(current_db) + suffix).unlink(missing_ok=True)
        shutil.copy2(staged_db, final_db)
        if os.name == "posix":
            os.chown(final_db, old_db_stat.st_uid, old_db_stat.st_gid)
            os.chmod(final_db, old_db_stat.st_mode & 0o777)
        os.replace(final_db, current_db)
        committed = True
    except Exception as restore_error:
        if not committed:
            try:
                final_db.unlink(missing_ok=True)
                for directory in placed:
                    if directory.exists() and not directory.is_symlink():
                        shutil.rmtree(directory)
                for saved, original in reversed(moved):
                    if saved.exists() and not original.exists():
                        os.replace(saved, original)
            except Exception as rollback_error:
                rollback_complete = False
                raise RuntimeError(
                    f"Restore rollback incomplete; recovery originals retained at {staging}"
                ) from rollback_error
        raise
    finally:
        if committed or rollback_complete:
            shutil.rmtree(staging, ignore_errors=True)


def _require_inactive(run=None) -> None:
    run = run or subprocess.run
    for unit in ("minutes.service", "minutes-worker.service"):
        result = run(["systemctl", "is-active", unit], check=False, capture_output=True, text=True)
        if result.stdout.strip() != "inactive" or result.returncode != 3:
            raise SystemExit(f"{unit} must be explicitly inactive before restore")


def restore_under_lock(backup: Path, current_db: Path, data_root: Path,
                       backup_root: Path, lock_path: Path) -> Path:
    """Hold the deployment flock from quiescence check through activation."""
    import fcntl
    for path in (backup, current_db, data_root, backup_root, lock_path):
        if path.is_symlink():
            raise ValueError("restore paths must not be symlinks")
    if current_db.parent.resolve(strict=True) != data_root.resolve(strict=True):
        raise ValueError("current database must be in the approved data directory")
    if backup.parent.resolve(strict=True) != backup_root.resolve(strict=True):
        raise ValueError("backup must be directly inside the approved backup directory")
    with lock_path.open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SystemExit("another deployment or restore is in progress") from error
        _require_inactive()
        safety = snapshot_current(current_db, data_root, backup_root)
        prepared = data_root / ("restore-" + uuid4().hex)
        try:
            prepare_restore(backup, current_db, prepared)
            _require_inactive()
            apply_prepared(prepared, current_db, data_root)
        finally:
            if prepared.exists() and not prepared.is_symlink():
                shutil.rmtree(prepared)
        prune(backup_root, keep_days=7)
        return safety


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    prune_parser = commands.add_parser("prune")
    prune_parser.add_argument("root", type=Path)
    prune_parser.add_argument("--keep-days", type=int, default=7)
    restore_parser = commands.add_parser("restore")
    restore_parser.add_argument("backup", type=Path)
    restore_parser.add_argument("--current-db", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prune":
        if args.root.resolve(strict=True) != Path("/var/backups/minutes"):
            raise SystemExit("prune is restricted to /var/backups/minutes")
        removed = prune(args.root, keep_days=args.keep_days)
        print(f"Pruned {len(removed)} expired backup(s)")
    else:
        if (args.backup.resolve(strict=True).parent != Path("/var/backups/minutes")
                or args.current_db.resolve(strict=True) != Path("/var/lib/minutes/minutes.db")):
            raise SystemExit("restore paths must remain in the approved Minutes data and backup directories")
        safety = restore_under_lock(args.backup, args.current_db, Path("/var/lib/minutes"),
                                    Path("/var/backups/minutes"),
                                    Path("/var/www/minutes/staging/tools/deploy.lock"))
        print(f"Restore applied. Pre-restore safety snapshot: {safety}; services remain stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
