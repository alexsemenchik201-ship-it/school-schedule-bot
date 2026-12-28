"""HTTP ingress for one allowlisted schedule conversation.

No MAX client, account session, AI agent, message history, or outbound action
is included here. The app is intentionally unusable until an authorized
upstream source is configured with a strong shared secret.
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict

from aiohttp import web

from max_bridge.security import (
    IngestRejected,
    MAX_BODY_BYTES,
    validate_message_payload,
    verify_signature,
)

REPLAY_CACHE_MAX = 10_000


def create_app(
    *,
    secret: str,
    allowed_chat_id: str,
    allowed_sender: str = "raspisanie94bot",
    on_message=None,
) -> web.Application:
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise ValueError("MAX_INGEST_SECRET must contain at least 32 bytes")
    if not allowed_chat_id:
        raise ValueError("MAX_INGEST_CHAT_ID is required")
    if allowed_sender != "raspisanie94bot":
        raise ValueError("only the configured school bot sender is supported")

    app = web.Application(client_max_size=MAX_BODY_BYTES)
    seen_nonces: OrderedDict[str, int] = OrderedDict()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "max_source_configured": True})

    async def ingest(request: web.Request) -> web.Response:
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
        for old_nonce, expiry in list(seen_nonces.items()):
            if expiry <= now:
                seen_nonces.pop(old_nonce, None)
        if nonce in seen_nonces:
            raise web.HTTPConflict(text="request replay rejected")
        if len(seen_nonces) >= REPLAY_CACHE_MAX:
            raise web.HTTPServiceUnavailable(text="replay protection capacity reached")
        seen_nonces[nonce] = now + 600

        if on_message is None:
            raise web.HTTPServiceUnavailable(text="schedule processor is not configured")
        result = on_message(message)
        if hasattr(result, "__await__"):
            await result
        return web.json_response({"accepted": True}, status=202)

    app.router.add_get("/health", health)
    app.router.add_post("/ingest/max", ingest)
    return app


def app_from_environment() -> web.Application:
    secret = os.environ.get("MAX_INGEST_SECRET", "")
    chat_id = os.environ.get("MAX_INGEST_CHAT_ID", "")
    if not secret or not chat_id:
        raise RuntimeError("MAX_INGEST_SECRET and MAX_INGEST_CHAT_ID are required")
    return create_app(secret=secret, allowed_chat_id=chat_id)


if __name__ == "__main__":
    web.run_app(app_from_environment(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
