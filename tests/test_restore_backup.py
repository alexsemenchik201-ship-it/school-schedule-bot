"""Safety tests for the manual SQLite recovery utility."""
import importlib.util
import os
import sqlite3
import tempfile
import shutil
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("restore_backup", ROOT / "restore_backup.py")
restore_backup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(restore_backup)


def make_database(path, user_ids):
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY)")
        connection.executemany(
            "INSERT INTO users (user_id) VALUES (?)",
            [(user_id,) for user_id in user_ids],
        )
        connection.commit()
    finally:
        connection.close()


class RestoreBackupSafetyTests(unittest.TestCase):
    def test_remote_key_must_stay_inside_application_prefix_and_match_snapshot_name(self):
        with patch.object(restore_backup, "APP_PREFIX", "school-schedule-bot"):
            self.assertTrue(restore_backup.remote_key_is_allowed(
                "school-schedule-bot/schedules-20261218T120000Z.sqlite3"
            ))
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "other-app/schedules-20261218T120000Z.sqlite3"
            ))
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "school-schedule-bot/schedules-latest.db"
            ))
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "school-schedule-bot/archive/schedules-20261218T120000Z.sqlite3"
            ))
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "school-schedule-bot/schedules-20261218.sqlite3"
            ))
        with patch.object(restore_backup, "APP_PREFIX", ""):
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "schedules-20261218T120000Z.sqlite3"
            ))
            self.assertFalse(restore_backup.remote_key_is_allowed(
                "school-schedule-bot/schedules-20261218T120000Z.sqlite3"
            ))

    def test_list_refuses_empty_prefix_without_contacting_s3(self):
        with patch.object(restore_backup, "APP_PREFIX", ""), \
             patch.object(restore_backup, "require_s3") as require_s3:
            with self.assertRaisesRegex(RuntimeError, "refusing to list the entire bucket"):
                restore_backup.list_backups()
            require_s3.assert_not_called()

    def test_snapshot_validation_rejects_corrupt_or_empty_database(self):
        with tempfile.TemporaryDirectory() as directory:
            corrupt = Path(directory) / "corrupt.sqlite3"
            corrupt.write_bytes(b"not a sqlite database")
            with self.assertRaises(Exception):
                restore_backup.snapshot_metrics(corrupt)

            empty = Path(directory) / "empty.sqlite3"
            sqlite3.connect(empty).close()
            with self.assertRaisesRegex(RuntimeError, "no application tables"):
                restore_backup.snapshot_metrics(empty)

    def test_apply_rejects_non_generated_staged_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-manual.sqlite3"
            staged.write_bytes(b"not used")
            with patch.object(restore_backup, "DATABASE_PATH", root / "live.sqlite3"), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir):
                with self.assertRaisesRegex(RuntimeError, "timestamped verified restore-stage"):
                    restore_backup.apply_restore(staged, f"RESTORE {staged.name}")

    def test_apply_requires_maintenance_flag_before_touching_live_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3"
            make_database(database, [1])
            make_database(staged, [2])
            with patch.object(restore_backup, "DATABASE_PATH", database), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.dict(os.environ, {}, clear=False):
                os.environ.pop("RESTORE_MAINTENANCE_MODE", None)
                with self.assertRaisesRegex(RuntimeError, "Refusing to replace"):
                    restore_backup.apply_restore(staged, f"RESTORE {staged.name}")
            self.assertEqual(restore_backup.snapshot_metrics(database), {"users": 1})

    def test_apply_creates_verified_rollback_and_replaces_only_test_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3"
            make_database(database, [1])
            make_database(staged, [2, 3])
            manifest = staged.with_suffix(staged.suffix + ".sha256")
            manifest.write_text(restore_backup.sha256_file(staged) + "\n", encoding="ascii")
            with patch.object(restore_backup, "DATABASE_PATH", database), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.object(restore_backup, "fetch_deletion_tombstones", return_value={}), \
                 patch.dict(os.environ, {"RESTORE_MAINTENANCE_MODE": "I_HAVE_STOPPED_THE_BOT"}):
                restore_backup.apply_restore(staged, f"RESTORE {staged.name}")
            self.assertEqual(restore_backup.snapshot_metrics(database), {"users": 2})
            rollback_files = list(backup_dir.glob("pre-restore-*.sqlite3"))
            self.assertEqual(len(rollback_files), 1)
            self.assertEqual(restore_backup.snapshot_metrics(rollback_files[0]), {"users": 1})




    def test_fetch_deletion_tombstones_reads_only_hmac_marker_objects(self):
        from io import BytesIO

        digest = "a" * 64
        marker = b'{"version":1,"deleted_at":"2026-12-19T12:00:00+00:00"}'

        class FakePaginator:
            def paginate(self, **kwargs):
                self.kwargs = kwargs
                return [{"Contents": [
                    {"Key": f"school-schedule-bot/deletion-tombstones/{digest}.json"},
                    {"Key": "school-schedule-bot/deletion-tombstones/ignore.txt"},
                ]}]

        class FakeS3:
            def get_paginator(self, name):
                self.paginator_name = name
                return FakePaginator()

            def get_object(self, **kwargs):
                return {"Body": BytesIO(marker)}

        client = FakeS3()
        with patch.dict(os.environ, {"DELETION_TOMBSTONE_KEY": "ab" * 32}), \
             patch.object(restore_backup, "APP_PREFIX", "school-schedule-bot"), \
             patch.object(restore_backup, "require_s3", return_value=(client, "bucket")):
            result = restore_backup.fetch_deletion_tombstones()

        self.assertEqual(list(result), [digest])
        self.assertEqual(result[digest], datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))

    def test_scrub_removes_only_accounts_deleted_after_snapshot_and_preserves_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "snapshot.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript("""
                CREATE TABLE users (user_id INTEGER PRIMARY KEY);
                CREATE TABLE schedules (user_id INTEGER, schedule_date TEXT);
                CREATE TABLE admin_users (user_id INTEGER PRIMARY KEY, role TEXT, added_by INTEGER);
                CREATE TABLE admin_audit_log (actor_id INTEGER, target_user_id INTEGER, action TEXT);
                INSERT INTO users VALUES (11), (22), (33), (99);
                INSERT INTO schedules VALUES (11, '2026-12-20'), (22, '2026-12-20'), (33, '2026-12-20');
                INSERT INTO admin_users VALUES (11, 'admin', 99), (99, 'owner', 11);
                INSERT INTO admin_audit_log VALUES (11, 22, 'test'), (22, 11, 'test');
            """)
            connection.commit()
            connection.close()

            backup_time = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
            with patch.dict(os.environ, {"DELETION_TOMBSTONE_KEY": "ab" * 32}):
                tombstones = {
                    restore_backup.deletion_tombstone_digest(11): datetime(2026, 12, 19, tzinfo=timezone.utc),
                    # This account was deleted, then re-registered before this snapshot.
                    restore_backup.deletion_tombstone_digest(22): datetime(2026, 12, 10, tzinfo=timezone.utc),
                }
                with patch.object(restore_backup, "ADMIN_USER_ID", "99"):
                    purged = restore_backup.scrub_deleted_accounts(database, backup_time, tombstones)

            self.assertEqual(purged, 1)
            connection = sqlite3.connect(database)
            try:
                self.assertEqual(connection.execute("SELECT user_id FROM users ORDER BY user_id").fetchall(), [(22,), (33,), (99,)])
                self.assertEqual(connection.execute("SELECT user_id FROM schedules ORDER BY user_id").fetchall(), [(22,), (33,)])
                self.assertEqual(connection.execute("SELECT user_id, role, added_by FROM admin_users").fetchall(), [(99, "owner", None)])
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM admin_audit_log").fetchone()[0], 0)
            finally:
                connection.close()

    def test_apply_fails_closed_when_deletion_ledger_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3"
            make_database(database, [1])
            make_database(staged, [2])
            manifest = staged.with_suffix(staged.suffix + ".sha256")
            manifest.write_text(restore_backup.sha256_file(staged) + "\n", encoding="ascii")
            with patch.object(restore_backup, "DATABASE_PATH", database), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.object(restore_backup, "fetch_deletion_tombstones", side_effect=RuntimeError("ledger unavailable")), \
                 patch.dict(os.environ, {"RESTORE_MAINTENANCE_MODE": "I_HAVE_STOPPED_THE_BOT"}):
                with self.assertRaisesRegex(RuntimeError, "ledger unavailable"):
                    restore_backup.apply_restore(staged, f"RESTORE {staged.name}")
            self.assertEqual(restore_backup.snapshot_metrics(database), {"users": 1})
            self.assertEqual(list(backup_dir.glob("pre-restore-*.sqlite3")), [])

    def test_apply_refuses_staged_file_changed_after_hash_manifest_was_created(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3"
            make_database(database, [1])
            make_database(staged, [2])
            manifest = staged.with_suffix(staged.suffix + ".sha256")
            manifest.write_text(restore_backup.sha256_file(staged), encoding="ascii")
            staged.unlink()
            make_database(staged, [3, 4])
            with patch.object(restore_backup, "DATABASE_PATH", database), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.dict(os.environ, {"RESTORE_MAINTENANCE_MODE": "I_HAVE_STOPPED_THE_BOT"}):
                with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                    restore_backup.apply_restore(staged, f"RESTORE {staged.name}")
            self.assertEqual(restore_backup.snapshot_metrics(database), {"users": 1})


    def test_stage_verifies_remote_digest_writes_manifest_and_leaves_live_database_untouched(self):
        class FakeS3:
            def __init__(self, source, digest):
                self.source = source
                self.digest = digest

            def head_object(self, **kwargs):
                return {"Metadata": {"sha256": self.digest}}

            def download_file(self, bucket, key, destination):
                shutil.copyfile(self.source, destination)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            live = root / "live.sqlite3"
            source = root / "remote.sqlite3"
            backup_dir = root / "backups"
            make_database(live, [11])
            make_database(source, [22, 23])
            digest = restore_backup.sha256_file(source)
            client = FakeS3(source, digest)
            with patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.object(restore_backup, "require_s3", return_value=(client, "bucket")):
                restore_backup.stage_backup(
                    "school-schedule-bot/schedules-20261218T120000Z.sqlite3"
                )
            staged = backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3"
            manifest = staged.with_suffix(staged.suffix + ".sha256")
            self.assertEqual(restore_backup.sha256_file(staged), digest)
            self.assertEqual(manifest.read_text(encoding="ascii").strip(), digest)
            self.assertEqual(restore_backup.snapshot_metrics(live), {"users": 1})
            self.assertEqual(restore_backup.snapshot_metrics(staged), {"users": 2})

    def test_stage_rejects_remote_digest_mismatch_without_creating_staged_file(self):
        class FakeS3:
            def __init__(self, source):
                self.source = source

            def head_object(self, **kwargs):
                return {"Metadata": {"sha256": "0" * 64}}

            def download_file(self, bucket, key, destination):
                shutil.copyfile(self.source, destination)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            live = root / "live.sqlite3"
            source = root / "remote.sqlite3"
            backup_dir = root / "backups"
            make_database(live, [11])
            make_database(source, [22])
            client = FakeS3(source)
            with patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.object(restore_backup, "require_s3", return_value=(client, "bucket")):
                with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                    restore_backup.stage_backup(
                        "school-schedule-bot/schedules-20261218T120000Z.sqlite3"
                    )
            self.assertFalse((backup_dir / "restore-stage-schedules-20261218T120000Z.sqlite3").exists())
            self.assertEqual(restore_backup.snapshot_metrics(live), {"users": 1})


if __name__ == "__main__":
    unittest.main()
