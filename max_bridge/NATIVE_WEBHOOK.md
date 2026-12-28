# Official MAX Bot API webhook receiver

This receiver is separate from the legacy signed `/ingest/max` endpoint. It
accepts the official MAX Bot API webhook contract at `POST /webhook/max`.

## Security and scope

- Verify the exact `X-Max-Bot-Api-Secret` header using constant-time comparison.
- Accept only `message_created` events from one configured group chat and the
  exact sender username `raspisanie94bot`.
- Require an identifiable sender. Channel posts without sender identity and
  personal dialogs are ignored.
- Store only accepted `(chat_id, message_id)` identifiers for replay
  protection. Message text is passed to the configured callback and is not
  stored or logged by this receiver.
- One replica only: SQLite replay protection is local to the mounted volume.
- The receiver returns HTTP 503 for a valid allowlisted message until a
  schedule processor callback is explicitly wired. This is intentional
  fail-closed behavior.

## Railway configuration

Use a separate service with the repository's root directory and start command:

```sh
python -m max_bridge.webhook_app
```

Mount a persistent volume at `/data` and configure:

- `MAX_WEBHOOK_SECRET`: the secret configured for the MAX Webhook subscription,
  at least 32 bytes.
- `MAX_INGEST_CHAT_ID`: exact group chat ID, stored as a string.
- `MAX_WEBHOOK_DB_PATH`: optional; defaults to
  `/data/max_webhook.sqlite3`.
- `PORT`: optional; defaults to 8080.

Webhook URL: `https://<service-domain>/webhook/max`.

## Do not subscribe MAX yet

The application currently has no schedule-processing callback. Do not create
the MAX subscription or deploy this receiver as a live ingestion service until
all of the following are true:

1. The school has authorized the integration bot and added it to the correct
   group chat with the required read permission.
2. The exact chat ID and webhook secret have been configured as Railway
   secrets.
3. The existing schedule parser is connected through an idempotent callback.
4. Tests cover real MAX event fixtures with secrets and IDs redacted.
5. The deployment is verified healthy before creating the subscription.

MAX retries webhook delivery when the endpoint does not return success. A
valid schedule message currently receives HTTP 503 while the processor is
unconfigured; this prevents silent loss but means a subscription must not be
created prematurely.
