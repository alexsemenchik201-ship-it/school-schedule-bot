"""Native MAX Bot API webhook receiver.

This module accepts MAX's official HTTPS webhook format only. It never logs in
as a user, reads private dialogs, sends messages, or stores message text.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from aiohttp import web

MAX_BODY_BYTES = 16 * 1024
MAX_TEXT_CHARS = 12_000
MAX_ID_CHARS = 128
MESSAGE_RETENTION_SECONDS = 365 * 24 * 60 * 60
SCHOOL_BOT_USERNAME = "raspisanie94bot"


class WebhookRejected(ValueError):
    """The MAX event is not a supported, allowlisted schedule message."""


def verify_max_secret(header_value: str | None, secret: str) -> bool:
    """Compare MAX's X-Max-Bot-Api-Secret header without timing leakage."""
    if not isinstance(header_value, str) or not isinstance(secret, str) or not secret:
        return False
    return hmac.compare_digest(header_value.encode("utf-8"), secret.encode("utf-8"))


def parse_max_update(
    raw_body: bytes,
    *,
    allowed_chat_id: str,
    allowed_sender: str = SCHOOL_BOT_USERNAME,
) -> dict[str, str] | None:
    """Return one allowlisted text message; return None for unrelated events.

    MAX sends Update objects with update_type='message_created' and a Message
    containing recipient.chat_id/chat_type, sender.username, and body.mid/text.
    Group chats are required because channel posts may not identify a sender.
    """
    if not isinstance(raw_body, bytes) or not raw_body or len(raw_body) > MAX_BODY_BYTES:
        raise WebhookRejected("invalid body size")
    try:
        update: Any = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WebhookRejected("invalid JSON") from None
    if not isinstance(update, dict):
        raise WebhookRejected("update must be an object")
    if update.get("update_type") != "message_created":
        return None

    message = update.get("message")
    if not isinstance(message, dict):
        raise WebhookRejected("message is missing")
    recipient = message.get("recipient")
    sender = message.get("sender")
    body = message.get("body")
    if not isinstance(recipient, dict) or not isinstance(sender, dict) or not isinstance(body, dict):
        raise WebhookRejected("message fields are incomplete")

    chat_id_value = recipient.get("chat_id", update.get("chat_id"))
    top_level_chat_id = update.get("chat_id")
    chat_type = recipient.get("chat_type")
    if isinstance(chat_id_value, bool) or not isinstance(chat_id_value, (str, int)):
        raise WebhookRejected("invalid chat id")
    chat_id = str(chat_id_value)
    if top_level_chat_id is not None:
        if isinstance(top_level_chat_id, bool) or not isinstance(top_level_chat_id, (str, int)):
            raise WebhookRejected("invalid top-level chat id")
        if str(top_level_chat_id) != chat_id:
            raise WebhookRejected("conflicting chat identifiers")
    username = sender.get("username")
    message_id = body.get("mid")
    text = body.get("text")

    # Fail closed: only a group chat with an identifiable exact sender.
    if chat_type != "chat":
        return None
    if chat_id != allowed_chat_id or username != allowed_sender:
        return None
    if not isinstance(message_id, str) or not message_id or len(message_id) > MAX_ID_CHARS:
        raise WebhookRejected("invalid message id")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
        raise WebhookRejected("invalid message text")
    return {
        "message_id": message_id,
        "chat_id": chat_id,
        "sender": username,
        "text": text,
    }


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
    on_message=None,
    database_path: str = "/data/max_webhook.sqlite3",
) -> web.Application:
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise ValueError("MAX_WEBHOOK_SECRET must contain at least 32 bytes")
    if not isinstance(allowed_chat_id, str) or not allowed_chat_id:
        raise ValueError("MAX_INGEST_CHAT_ID is required")
    if not isinstance(database_path, str) or not database_path:
        raise ValueError("a persistent database path is required")

    _initialize_store(database_path)
    app = web.Application(client_max_size=MAX_BODY_BYTES)
    ingest_lock = asyncio.Lock()

    async def health(_request: web.Request) -> web.Response:
        ready = on_message is not None
        return web.json_response({
            "status": "ok",
            "processor_configured": ready,
            "ingest_ready": ready,
        })

    async def webhook(request: web.Request) -> web.Response:
        if not verify_max_secret(
            request.headers.get("X-Max-Bot-Api-Secret"), secret
        ):
            raise web.HTTPUnauthorized(text="invalid webhook secret")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="application/json required")
        raw_body = await request.read()
        try:
            message = parse_max_update(
                raw_body, allowed_chat_id=allowed_chat_id
            )
        except WebhookRejected:
            # A malformed or unrelated event is not retried indefinitely.
            return web.json_response({"accepted": False, "ignored": True})

        if message is None:
            return web.json_response({"accepted": False, "ignored": True})
        if on_message is None:
            raise web.HTTPServiceUnavailable(text="schedule processor is not configured")

        async with ingest_lock:
            now = int(time.time())
            try:
                with closing(_connect(database_path)) as connection, connection:
                    connection.execute(
                        "DELETE FROM accepted_messages WHERE accepted_at <= ?",
                        (now - MESSAGE_RETENTION_SECONDS,),
                    )
                    duplicate = connection.execute(
                        "SELECT 1 FROM accepted_messages WHERE chat_id = ? AND message_id = ?",
                        (message["chat_id"], message["message_id"]),
                    ).fetchone()
                    if duplicate:
                        return web.json_response({"accepted": True, "duplicate": True})
            except sqlite3.Error:
                raise web.HTTPServiceUnavailable(text="persistent replay store unavailable") from None

            try:
                result = on_message(message)
                if hasattr(result, "__await__"):
                    await result
            except Exception:
                raise web.HTTPServiceUnavailable(
                    text="schedule processor failed; MAX may retry this event"
                ) from None

            try:
                with closing(_connect(database_path)) as connection, connection:
                    connection.execute(
                        """
                        INSERT INTO accepted_messages (chat_id, message_id, accepted_at)
                        VALUES (?, ?, ?)
                        """,
                        (message["chat_id"], message["message_id"], now),
                    )
            except sqlite3.IntegrityError:
                return web.json_response({"accepted": True, "duplicate": True})
            except sqlite3.Error:
                raise web.HTTPServiceUnavailable(
                    text="could not persist accepted message; processor must be idempotent"
                ) from None

        return web.json_response({"accepted": True}, status=200)

    app.router.add_get("/health", health)
    app.router.add_post("/webhook/max", webhook)
    return app


def app_from_environment() -> web.Application:
    secret = os.environ.get("MAX_WEBHOOK_SECRET", "")
    chat_id = os.environ.get("MAX_INGEST_CHAT_ID", "")
    database_path = os.environ.get("MAX_WEBHOOK_DB_PATH", "/data/max_webhook.sqlite3")
    if not secret or not chat_id:
        raise RuntimeError("MAX_WEBHOOK_SECRET and MAX_INGEST_CHAT_ID are required")
    return create_app(
        secret=secret,
        allowed_chat_id=chat_id,
        database_path=database_path,
    )


if __name__ == "__main__":
    web.run_app(
        app_from_environment(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
    )
