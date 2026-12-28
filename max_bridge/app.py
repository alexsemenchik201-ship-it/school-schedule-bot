"""HTTP ingress for one allowlisted schedule conversation.

This service has no MAX client, account session, AI agent, message history,
or outbound action. Only accepted message identifiers are persisted.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import closing
import sqlite3
import time
from pathlib import Path

from aiohttp import web

from max_bridge.security import (
    IngestRejected,
    MAX_BODY_BYTES,
    validate_message_payload,
    verify_signature,
)

NONCE_RETENTION_SECONDS = 600
MESSAGE_RETENTION_SECONDS = 365 * 24 * 60 * 60
MAX_STORED_NONCES = 10_000


def _connect(database_path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(database_path, timeout=10)
    connection.execute("PRAGMA busy_timeout = 10000")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def _initialize_store(database_path: str) -> None:
    if database_path != ":memory:":
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(database_path)) as connection, connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS accepted_nonces (
                nonce TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS accepted_messages (
                chat_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                accepted_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, message_id)
            )
            """
        )


def create_app(
    *,
    secret: str,
    allowed_chat_id: str,
    allowed_sender: str = "raspisanie94bot",
    on_message=None,
    database_path: str = "/data/max_ingest.sqlite3",
) -> web.Application:
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise ValueError("MAX_INGEST_SECRET must contain at least 32 bytes")
    if not isinstance(allowed_chat_id, str) or not allowed_chat_id:
        raise ValueError("MAX_INGEST_CHAT_ID is required")
    if allowed_sender != "raspisanie94bot":
        raise ValueError("only the configured school bot sender is supported")
    if not isinstance(database_path, str) or not database_path:
        raise ValueError("a persistent database path is required")

    _initialize_store(database_path)
    app = web.Application(client_max_size=MAX_BODY_BYTES)
    # Railway must keep this service at one replica. The SQLite uniqueness
    # constraints remain the durable guard if the process is restarted.
    ingest_lock = asyncio.Lock()

    async def health(_request: web.Request) -> web.Response:
        processor_ready = on_message is not None
        return web.json_response({
            "status": "ok",
            "processor_configured": processor_ready,
            "ingest_ready": processor_ready,
        })

    async def ingest(request: web.Request) -> web.Response:
        if on_message is None:
            raise web.HTTPServiceUnavailable(text="schedule processor is not configured")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="application/json required")

        raw_body = await request.read()
        timestamp = request.headers.get("X-Ingest-Timestamp")
        nonce = request.headers.get("X-Ingest-Nonce")
        signature = request.headers.get("X-Ingest-Signature")
        if not verify_signature(raw_body, timestamp, nonce, signature, secret):
            raise web.HTTPUnauthorized(text="invalid request authentication")
        try:
            message = validate_message_payload(
                raw_body,
                allowed_chat_id=allowed_chat_id,
                allowed_sender=allowed_sender,
            )
        except IngestRejected:
            raise web.HTTPForbidden(text="message source or format rejected") from None

        now = int(time.time())
        async with ingest_lock:
            try:
                with closing(_connect(database_path)) as connection, connection:
                    connection.execute(
                        "DELETE FROM accepted_nonces WHERE expires_at <= ?", (now,)
                    )
                    connection.execute(
                        "DELETE FROM accepted_messages WHERE accepted_at <= ?",
                        (now - MESSAGE_RETENTION_SECONDS,),
                    )
                    if connection.execute(
                        "SELECT 1 FROM accepted_nonces WHERE nonce = ?", (nonce,)
                    ).fetchone():
                        raise web.HTTPConflict(text="request replay rejected")
                    if connection.execute(
                        "SELECT 1 FROM accepted_messages WHERE chat_id = ? AND message_id = ?",
                        (message["chat_id"], message["message_id"]),
                    ).fetchone():
                        raise web.HTTPConflict(text="message already accepted")
                    nonce_count = connection.execute(
                        "SELECT COUNT(*) FROM accepted_nonces"
                    ).fetchone()[0]
                    if nonce_count >= MAX_STORED_NONCES:
                        raise web.HTTPServiceUnavailable(
                            text="replay protection capacity reached"
                        )
            except sqlite3.Error:
                raise web.HTTPServiceUnavailable(
                    text="persistent replay store unavailable"
                ) from None

            # Do not mark the request as accepted until processing succeeds.
            # A failed processor can therefore be retried with the same nonce.
            try:
                result = on_message(message)
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                raise web.HTTPServiceUnavailable(
                    text="schedule processor failed; request may be retried"
                ) from None

            try:
                with closing(_connect(database_path)) as connection, connection:
                    connection.execute(
                        "INSERT INTO accepted_nonces (nonce, expires_at) VALUES (?, ?)",
                        (nonce, now + NONCE_RETENTION_SECONDS),
                    )
                    connection.execute(
                        """
                        INSERT INTO accepted_messages (chat_id, message_id, accepted_at)
                        VALUES (?, ?, ?)
                        """,
                        (message["chat_id"], message["message_id"], now),
                    )
            except sqlite3.IntegrityError:
                raise web.HTTPConflict(text="request or message already accepted") from None
            except sqlite3.Error:
                # The processor may already have run. It must be idempotent by
                # (chat_id, message_id) before this receiver is wired to it.
                raise web.HTTPServiceUnavailable(
                    text="could not persist acceptance; safe retry requires idempotent processor"
                ) from None

        return web.json_response({"accepted": True}, status=202)

    app.router.add_get("/health", health)
    app.router.add_post("/ingest/max", ingest)
    return app


def app_from_environment() -> web.Application:
    secret = os.environ.get("MAX_INGEST_SECRET", "")
    chat_id = os.environ.get("MAX_INGEST_CHAT_ID", "")
    database_path = os.environ.get("MAX_INGEST_DB_PATH", "/data/max_ingest.sqlite3")
    if not secret or not chat_id:
        raise RuntimeError("MAX_INGEST_SECRET and MAX_INGEST_CHAT_ID are required")
    return create_app(
        secret=secret,
        allowed_chat_id=chat_id,
        database_path=database_path,
    )


if __name__ == "__main__":
    web.run_app(app_from_environment(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
