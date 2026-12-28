# Isolated MAX schedule ingress (pre-integration)

This is a **receiver-side security boundary**, not a MAX client. It does not
log in to MAX, scan chats, scrape message history, or hold a MAX account
session. No QR code, password, cookie, or MAX session file belongs in this
service.

## Current status

- A signed HTTPS request can be accepted only from a configured upstream
  adapter, only for one configured dialog ID, and only when the sender is
  exactly `raspisanie94bot`.
- The payload is text-only and has a strict schema and size limit.
- HMAC-SHA256 authentication includes a timestamp and unique nonce; requests
  outside a five-minute window and repeated nonces are rejected.
- Invalid signatures, other dialogs, other senders, extra fields, and empty
  messages are rejected.
- The service fails closed with HTTP 503 until a schedule-processing callback
  is explicitly attached.
- No message is written to logs or persisted by this module.
- There is no AI tool access, outbound MAX action, or ability to send messages.

## Required configuration

- `MAX_INGEST_SECRET`: random secret of at least 32 bytes.
- `MAX_INGEST_CHAT_ID`: exact private-dialog identifier to allow.
- `MAX_INGEST_DB_PATH`: SQLite file path (defaults to `/data/max_ingest.sqlite3`); mount a persistent Railway volume at `/data` before deployment. Only accepted message IDs and nonce expiries are stored, never message text. Message IDs are retained for 365 days; nonces for 10 minutes.\n- `PORT`: optional HTTP port (defaults to 8080).

The secret must be generated and stored as a Railway secret variable, never
committed to Git, included in a URL, or printed in logs. The upstream adapter
must sign the exact raw request body with:

```
HMAC-SHA256(secret, timestamp + "." + nonce + "." + raw_body)
```

and send `X-Ingest-Timestamp`, `X-Ingest-Nonce`, and
`X-Ingest-Signature: sha256=<hex>`.

## Important boundary

Run exactly one replica when using the SQLite volume; this receiver is designed as a single-writer service. The `/health` endpoint reports `ingest_ready: false` until a schedule-processing callback is wired. The receiver's allowlist is not a substitute for authorization by MAX. A
separately approved upstream integration is still required. Do not connect an
unofficial personal-account scraper or upload a MAX session file here. Until
the source is authorized and its identity can be verified, keep this service
undeployed and do not enter a QR code.

## Local tests

```bash
python -m unittest discover -s tests -p 'test_max_bridge.py' -v
```
