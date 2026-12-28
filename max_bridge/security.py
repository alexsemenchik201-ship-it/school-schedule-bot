"""Strict validation for an isolated, signed schedule-message ingress.

This module deliberately does not log, persist, fetch, or send MAX messages.
A separately authorized upstream adapter must submit one already-selected
message using the configured chat allowlist and an HMAC-signed request.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from typing import Any

MAX_BODY_BYTES = 16 * 1024
MAX_TEXT_CHARS = 12_000
MAX_ID_CHARS = 128
TIMESTAMP_TOLERANCE_SECONDS = 300
_ALLOWED_FIELDS = {"message_id", "chat_id", "sender", "text"}


class IngestRejected(ValueError):
    """Raised when an incoming message fails a security or schema check."""


def verify_signature(
    raw_body: bytes,
    timestamp_header: str | None,
    nonce_header: str | None,
    signature_header: str | None,
    secret: str | bytes,
    *,
    now: int | None = None,
) -> bool:
    """Verify HMAC-SHA256 over '<timestamp>.<nonce>.<raw body>'."""
    if not isinstance(raw_body, bytes) or len(raw_body) > MAX_BODY_BYTES:
        return False
    if not isinstance(timestamp_header, str) or not re.fullmatch(r"[0-9]{10}", timestamp_header):
        return False
    if not isinstance(nonce_header, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce_header):
        return False
    if not isinstance(signature_header, str) or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature_header):
        return False
    current = int(time.time() if now is None else now)
    timestamp = int(timestamp_header)
    if abs(current - timestamp) > TIMESTAMP_TOLERANCE_SECONDS:
        return False
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    if not isinstance(key, bytes) or len(key) < 32:
        return False
    signed = timestamp_header.encode("ascii") + b"." + nonce_header.encode("ascii") + b"." + raw_body
    expected = "sha256=" + hmac.new(key, signed, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def validate_message_payload(
    raw_body: bytes,
    *,
    allowed_chat_id: str,
    allowed_sender: str,
) -> dict[str, str]:
    """Accept only a text message from one configured dialog and one exact sender."""
    if not isinstance(raw_body, bytes) or not raw_body or len(raw_body) > MAX_BODY_BYTES:
        raise IngestRejected("invalid body size")
    try:
        payload: Any = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise IngestRejected("invalid JSON") from None
    if not isinstance(payload, dict) or set(payload) != _ALLOWED_FIELDS:
        raise IngestRejected("unexpected payload shape")
    for field in ("message_id", "chat_id", "sender", "text"):
        if not isinstance(payload[field], str) or not payload[field]:
            raise IngestRejected("invalid field")
    if any(len(payload[field]) > MAX_ID_CHARS for field in ("message_id", "chat_id", "sender")):
        raise IngestRejected("identifier too long")
    if len(payload["text"]) > MAX_TEXT_CHARS:
        raise IngestRejected("message too long")
    if payload["chat_id"] != allowed_chat_id or payload["sender"] != allowed_sender:
        raise IngestRejected("source is not allowlisted")
    if not payload["text"].strip():
        raise IngestRejected("empty message")
    return {field: payload[field] for field in ("message_id", "chat_id", "sender", "text")}
