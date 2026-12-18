#!/usr/bin/env python3
"""Safe, manual recovery utility for the School Schedule Bot SQLite database.

Run with the bot stopped for --apply. This tool never changes the database in
--list or --stage mode. See RESTORE.md for the operational procedure.
"""
import argparse
import hashlib
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", "./data/schedules.db")).resolve()
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", str(DATABASE_PATH.parent / "backups"))).resolve()
APP_PREFIX = os.environ.get("BACKUP_S3_PREFIX", "school-schedule-bot").strip("/")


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
        or re.fullmatch(r"restore-stage-schedules-\\d{8}T\\d{6}Z\\.sqlite3", staged.name) is None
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
