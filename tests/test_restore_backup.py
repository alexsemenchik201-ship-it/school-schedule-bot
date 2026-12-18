"""Safety tests for the manual SQLite recovery utility."""
import importlib.util
import os
import sqlite3
import tempfile
import unittest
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

    def test_apply_requires_maintenance_flag_before_touching_live_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-test.sqlite3"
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
            staged = backup_dir / "restore-stage-schedules-test.sqlite3"
            make_database(database, [1])
            make_database(staged, [2, 3])
            manifest = staged.with_suffix(staged.suffix + ".sha256")
            manifest.write_text(restore_backup.sha256_file(staged) + "\n", encoding="ascii")
            with patch.object(restore_backup, "DATABASE_PATH", database), \
                 patch.object(restore_backup, "BACKUP_DIR", backup_dir), \
                 patch.dict(os.environ, {"RESTORE_MAINTENANCE_MODE": "I_HAVE_STOPPED_THE_BOT"}):
                restore_backup.apply_restore(staged, f"RESTORE {staged.name}")
            self.assertEqual(restore_backup.snapshot_metrics(database), {"users": 2})
            rollback_files = list(backup_dir.glob("pre-restore-*.sqlite3"))
            self.assertEqual(len(rollback_files), 1)
            self.assertEqual(restore_backup.snapshot_metrics(rollback_files[0]), {"users": 1})


    def test_apply_refuses_staged_file_changed_after_hash_manifest_was_created(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "live.sqlite3"
            backup_dir = root / "backups"
            backup_dir.mkdir()
            staged = backup_dir / "restore-stage-schedules-test.sqlite3"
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


if __name__ == "__main__":
    unittest.main()
