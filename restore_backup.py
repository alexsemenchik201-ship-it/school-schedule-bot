#!/usr/bin/env python3
"""Safe, manual recovery utility for the School Schedule Bot SQLite database.

Run with the bot stopped for --apply. This tool never changes the database in
--list or --stage mode. See RESTORE.md for the operational procedure.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", "./data/schedules.db")).resolve()
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", str(DATABASE_PATH.parent / "backups"))).resolve()
APP_PREFIX = os.environ.get("BACKUP_S3_PREFIX", "school-schedule-bot").strip("/")
ADMIN_USER_ID = os.environ.get("ADMIN_USER_ID", "").strip()


def require_s3():
    values = {
        "bucket": os.environ.get("BACKUP_S3_BUCKET", "").strip(),
        "endpoint": os.environ.get("BACKUP_S3_ENDPOINT", "").strip(),
        "access_key": os.environ.get("BACKUP_S3_ACCESS_KEY", "").strip(),
        "secret_key": os.environ.get("BACKUP_S3_SECRET_KEY", "").strip(),
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError("Missing S3 settings: " + ", ".join(missing))
    import boto3
    client = boto3.client(
        "s3",
        endpoint_url=values["endpoint"],
        aws_access_key_id=values["access_key"],
        aws_secret_access_key=values["secret_key"],
        region_name=os.environ.get("BACKUP_S3_REGION", "us-east-1"),
    )
    return client, values["bucket"]


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_metrics(path):
    connection = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, timeout=20)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("SQLite integrity_check failed")
        names = [
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        if not names:
            raise RuntimeError("Database has no application tables")
        counts = {}
        for name in names:
            quoted = '"' + name.replace('"', '""') + '"'
            counts[name] = connection.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
        return counts
    finally:
        connection.close()



def deletion_tombstone_digest(user_id):
    raw_key = os.environ.get("DELETION_TOMBSTONE_KEY", "").strip()
    try:
        key = bytes.fromhex(raw_key)
    except ValueError as exc:
        raise RuntimeError("Deletion tombstone key is missing or invalid") from exc
    if len(key) < 32:
        raise RuntimeError("Deletion tombstone key must contain at least 32 random bytes")
    return hmac.new(key, f"telegram-user:{int(user_id)}".encode("ascii"), hashlib.sha256).hexdigest()


def fetch_deletion_tombstones():
    """Read verified pseudonymous deletion markers; fail closed if the ledger is unavailable."""
    if not APP_PREFIX:
        raise RuntimeError("BACKUP_S3_PREFIX must be configured to read deletion markers")
    deletion_tombstone_digest(0)  # Validate the persistent HMAC key even when the ledger is empty.
    client, bucket = require_s3()
    marker_prefix = f"{APP_PREFIX}/deletion-tombstones/"
    paginator = client.get_paginator("list_objects_v2")
    tombstones = {}
    for page in paginator.paginate(Bucket=bucket, Prefix=marker_prefix):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            marker_name = key[len(marker_prefix):] if key.startswith(marker_prefix) else ""
            digest = marker_name[:-5] if marker_name.endswith(".json") else ""
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                continue
            response = client.get_object(Bucket=bucket, Key=key)
            try:
                marker = json.loads(response["Body"].read().decode("utf-8"))
            finally:
                response["Body"].close()
            if not isinstance(marker, dict) or marker.get("version") != 1:
                raise RuntimeError("Deletion marker format is invalid; refusing to restore")
            try:
                deleted_at = datetime.fromisoformat(marker["deleted_at"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError("Deletion marker timestamp is invalid; refusing to restore") from exc
            if deleted_at.tzinfo is None:
                raise RuntimeError("Deletion marker timestamp has no timezone; refusing to restore")
            tombstones[digest] = deleted_at.astimezone(timezone.utc)
    return tombstones


def scrub_deleted_accounts(database_path, backup_created_at, tombstones):
    """Remove only accounts deleted after this snapshot; preserve later re-registrations."""
    if not tombstones:
        return 0
    connection = sqlite3.connect(str(database_path), timeout=20)
    try:
        table_columns = {}
        for (table_name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            quoted = '"' + table_name.replace('"', '""') + '"'
            columns = {
                row[1] for row in connection.execute(f"PRAGMA table_info({quoted})").fetchall()
            }
            table_columns[table_name] = columns

        candidate_ids = set()
        for table_name, columns in table_columns.items():
            quoted = '"' + table_name.replace('"', '""') + '"'
            for column in ("user_id", "actor_id", "target_user_id"):
                if column in columns:
                    candidate_ids.update(
                        int(row[0]) for row in connection.execute(
                            f"SELECT DISTINCT {column} FROM {quoted} WHERE {column} IS NOT NULL"
                        ).fetchall()
                    )

        deleted_ids = []
        for user_id in candidate_ids:
            digest = deletion_tombstone_digest(user_id)
            deleted_at = tombstones.get(digest)
            if deleted_at and deleted_at > backup_created_at:
                deleted_ids.append(user_id)
        if not deleted_ids:
            return 0

        preserve_owner_id = int(ADMIN_USER_ID) if ADMIN_USER_ID.isdigit() else None
        connection.execute("BEGIN IMMEDIATE")
        for user_id in deleted_ids:
            for table_name, columns in table_columns.items():
                quoted = '"' + table_name.replace('"', '""') + '"'
                if "user_id" in columns and not (
                    table_name == "admin_users" and user_id == preserve_owner_id
                ):
                    connection.execute(
                        f"DELETE FROM {quoted} WHERE user_id = ?", (user_id,)
                    )
                if table_name == "admin_users" and "added_by" in columns:
                    connection.execute(
                        f"UPDATE {quoted} SET added_by = NULL WHERE added_by = ?",
                        (user_id,),
                    )
                if table_name == "admin_audit_log":
                    audit_columns = columns & {"actor_id", "target_user_id"}
                    if audit_columns == {"actor_id", "target_user_id"}:
                        connection.execute(
                            f"DELETE FROM {quoted} WHERE actor_id = ? OR target_user_id = ?",
                            (user_id, user_id),
                        )
        connection.commit()
        return len(deleted_ids)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def remote_key_is_allowed(key):
    name = key.rsplit("/", 1)[-1]
    parent = key.rsplit("/", 1)[0] if "/" in key else ""
    return (
        bool(APP_PREFIX)
        and parent == APP_PREFIX
        and Path(name).name == name
        and re.fullmatch(r"schedules-\d{8}T\d{6}Z\.sqlite3", name) is not None
    )


def list_backups():
    if not APP_PREFIX:
        raise RuntimeError("BACKUP_S3_PREFIX must be configured; refusing to list the entire bucket")
    client, bucket = require_s3()
    prefix = f"{APP_PREFIX}/"
    paginator = client.get_paginator("list_objects_v2")
    entries = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key", "")
            if remote_key_is_allowed(key):
                entries.append(item)
    entries.sort(key=lambda item: item.get("LastModified") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    if not entries:
        print("No matching remote SQLite backups found.")
        return
    for item in entries:
        stamp = item.get("LastModified")
        print(f"{stamp.isoformat() if stamp else 'unknown'}  {item.get('Size', 0)} bytes  {item['Key']}")


def stage_backup(key):
    if not remote_key_is_allowed(key):
        raise RuntimeError("Refusing a key outside the configured application backup prefix")
    client, bucket = require_s3()
    metadata = client.head_object(Bucket=bucket, Key=key)
    expected_digest = (metadata.get("Metadata") or {}).get("sha256", "").lower()
    if len(expected_digest) != 64 or any(ch not in "0123456789abcdef" for ch in expected_digest):
        raise RuntimeError("Remote object has no valid SHA-256 metadata")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    destination = BACKUP_DIR / f"restore-stage-{Path(key).name}"
    temporary = destination.with_name(destination.name + ".download")
    try:
        client.download_file(bucket, key, str(temporary))
        actual_digest = sha256_file(temporary)
        if actual_digest != expected_digest:
            raise RuntimeError("Downloaded file SHA-256 does not match remote metadata")
        metrics = snapshot_metrics(temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
        # Bind the staged file to the digest verified against remote object metadata.
        manifest = destination.with_suffix(destination.suffix + ".sha256")
        manifest_tmp = manifest.with_name(manifest.name + ".tmp")
        manifest_tmp.write_text(actual_digest + "\n", encoding="ascii")
        os.chmod(manifest_tmp, 0o600)
        os.replace(manifest_tmp, manifest)
        print(f"Staged and verified: {destination}")
        print(f"SHA-256: {actual_digest}")
        print(f"Tables: {len(metrics)}; total rows: {sum(metrics.values())}")
        print("Core counts: " + repr({name: metrics[name] for name in (
            "users", "schedules", "photo_queue", "onboarding", "admin_users", "photo_usage"
        ) if name in metrics}))
    finally:
        temporary.unlink(missing_ok=True)


def apply_restore(staged_arg, confirmation):
    staged = Path(staged_arg).resolve()
    if (
        staged.parent != BACKUP_DIR
        or not staged.is_file()
        or re.fullmatch(r"restore-stage-schedules-\d{8}T\d{6}Z\.sqlite3", staged.name) is None
    ):
        raise RuntimeError("Staged file must be a timestamped verified restore-stage file inside BACKUP_DIR")
    required_mode = "I_HAVE_STOPPED_THE_BOT"
    if os.environ.get("RESTORE_MAINTENANCE_MODE") != required_mode:
        raise RuntimeError(
            "Refusing to replace the live database. Stop the Railway bot service first, "
            f"then set RESTORE_MAINTENANCE_MODE={required_mode} for this one-off command."
        )
    if confirmation != f"RESTORE {staged.name}":
        raise RuntimeError(f"Confirmation mismatch. Pass exactly: RESTORE {staged.name}")
    if not DATABASE_PATH.exists():
        raise RuntimeError(f"Current database does not exist: {DATABASE_PATH}")

    # Re-check the exact staged bytes immediately before any live-database operation.
    manifest = staged.with_suffix(staged.suffix + ".sha256")
    if not manifest.is_file():
        raise RuntimeError("Staged backup SHA-256 manifest is missing; stage the remote backup again")
    expected_digest = manifest.read_text(encoding="ascii").strip().lower()
    if len(expected_digest) != 64 or any(ch not in "0123456789abcdef" for ch in expected_digest):
        raise RuntimeError("Staged backup SHA-256 manifest is invalid")
    if sha256_file(staged) != expected_digest:
        raise RuntimeError("Staged backup SHA-256 mismatch; refusing to restore modified file")

    # A stale snapshot must never reintroduce accounts deleted after it was created.
    timestamp_prefix = "restore-stage-schedules-"
    timestamp_suffix = ".sqlite3"
    backup_stamp = staged.name[len(timestamp_prefix):-len(timestamp_suffix)]
    if (
        not staged.name.startswith(timestamp_prefix)
        or not staged.name.endswith(timestamp_suffix)
        or len(backup_stamp) != 16
        or backup_stamp[8] != "T"
        or not backup_stamp.endswith("Z")
        or not backup_stamp[:-1].replace("T", "").isdigit()
    ):
        raise RuntimeError("Could not determine staged backup creation time")
    backup_created_at = datetime.strptime(
        backup_stamp, "%Y%m%dT%H%M%SZ"
    ).replace(tzinfo=timezone.utc)
    tombstones = fetch_deletion_tombstones()
    purged_accounts = scrub_deleted_accounts(staged, backup_created_at, tombstones)
    if purged_accounts:
        expected_digest = sha256_file(staged)
        manifest_tmp = manifest.with_name(manifest.name + ".tmp")
        manifest_tmp.write_text(expected_digest + "\\n", encoding="ascii")
        os.chmod(manifest_tmp, 0o600)
        os.replace(manifest_tmp, manifest)
        print(f"Applied deletion markers to staged backup: accounts={purged_accounts}")

    # Validate the staged source before touching the current database.
    staged_metrics = snapshot_metrics(staged)
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safety_copy = BACKUP_DIR / f"pre-restore-{stamp}.sqlite3"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    # Create an independent rollback snapshot using SQLite's backup API.
    source = sqlite3.connect(str(DATABASE_PATH), timeout=30)
    destination = sqlite3.connect(str(safety_copy), timeout=30)
    try:
        checkpoint = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint and checkpoint[0] != 0:
            raise RuntimeError(f"Could not checkpoint current database WAL: {checkpoint}")
        source.backup(destination)
        destination.commit()
    finally:
        destination.close()
        source.close()
    os.chmod(safety_copy, 0o600)
    current_metrics = snapshot_metrics(safety_copy)
    print(f"Current database rollback snapshot verified: {safety_copy}")
    print(f"Current tables={len(current_metrics)} rows={sum(current_metrics.values())}")
    print(f"Incoming tables={len(staged_metrics)} rows={sum(staged_metrics.values())}")

    # The bot must remain stopped throughout this operation.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(DATABASE_PATH) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    replacement = DATABASE_PATH.with_name(DATABASE_PATH.name + ".restore-new")
    try:
        with staged.open("rb") as src, replacement.open("wb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(replacement, 0o600)
        os.replace(replacement, DATABASE_PATH)
        installed_metrics = snapshot_metrics(DATABASE_PATH)
        if installed_metrics != staged_metrics:
            raise RuntimeError("Installed database verification differs from staged backup")
        print("RESTORE SUCCESS: replacement database passed integrity and row-count checks.")
        print(f"Rollback copy retained at: {safety_copy}")
    except Exception:
        replacement.unlink(missing_ok=True)
        # Restore the pre-restore snapshot if the replacement failed verification.
        rollback = DATABASE_PATH.with_name(DATABASE_PATH.name + ".rollback")
        with safety_copy.open("rb") as src, rollback.open("wb") as dst:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(rollback, 0o600)
        os.replace(rollback, DATABASE_PATH)
        raise


def main():
    parser = argparse.ArgumentParser(description="Manual Backblaze B2 SQLite recovery utility")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--list", action="store_true", help="List matching remote backups")
    actions.add_argument("--stage", metavar="REMOTE_KEY", help="Download and verify a remote backup without changing the live DB")
    actions.add_argument("--apply", metavar="STAGED_FILE", help="Replace DB from a staged backup; requires bot stopped and explicit confirmation")
    parser.add_argument("--confirm", default="", help='Must equal "RESTORE <staged filename>" for --apply')
    args = parser.parse_args()
    if args.list:
        list_backups()
    elif args.stage:
        stage_backup(args.stage)
    else:
        apply_restore(args.apply, args.confirm)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
