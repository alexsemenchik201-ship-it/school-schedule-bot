"""Security regression tests for the isolated MAX schedule ingress."""
import hashlib
import hmac
import json
import unittest
import time

from aiohttp.test_utils import TestClient, TestServer

from max_bridge.app import create_app
from max_bridge.security import IngestRejected, validate_message_payload, verify_signature

SECRET = "test-secret-with-at-least-thirty-two-bytes"
NOW = 1_800_000_000
CHAT_ID = "private-dialog-123"
SENDER = "raspisanie94bot"
NONCE = "nonce_1234567890123456"


def make_body(**overrides):
    payload = {
        "message_id": "message-1",
        "chat_id": CHAT_ID,
        "sender": SENDER,
        "text": "28.12-31.12\\nПонедельник\\n08:00–08:40 Математика",
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def signed_headers(body, *, timestamp=None, nonce=NONCE):
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    signed = stamp.encode() + b"." + nonce.encode() + b"." + body
    digest = hmac.new(SECRET.encode(), signed, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Ingest-Timestamp": stamp,
        "X-Ingest-Nonce": nonce,
        "X-Ingest-Signature": "sha256=" + digest,
    }


class SignatureTests(unittest.TestCase):
    def test_accepts_valid_signature(self):
        body = make_body()
        headers = signed_headers(body, timestamp=NOW)
        self.assertTrue(verify_signature(body, headers["X-Ingest-Timestamp"],
                                         headers["X-Ingest-Nonce"], headers["X-Ingest-Signature"],
                                         SECRET, now=NOW))

    def test_rejects_tampering_expired_and_weak_secret(self):
        body = make_body()
        headers = signed_headers(body, timestamp=NOW)
        self.assertFalse(verify_signature(body + b" ", headers["X-Ingest-Timestamp"],
                                           headers["X-Ingest-Nonce"], headers["X-Ingest-Signature"],
                                           SECRET, now=NOW))
        self.assertFalse(verify_signature(body, str(NOW - 301), headers["X-Ingest-Nonce"],
                                           headers["X-Ingest-Signature"], SECRET, now=NOW))
        self.assertFalse(verify_signature(body, headers["X-Ingest-Timestamp"],
                                           headers["X-Ingest-Nonce"], headers["X-Ingest-Signature"],
                                           "short", now=NOW))

    def test_rejects_oversized_body_and_malformed_headers(self):
        self.assertFalse(verify_signature(b"x" * (16 * 1024 + 1), str(NOW), NONCE,
                                           "bad", SECRET, now=NOW))
        self.assertFalse(verify_signature(b"x", "not-a-time", NONCE,
                                           "sha256=" + "0" * 64, SECRET, now=NOW))


class PayloadTests(unittest.TestCase):
    def test_accepts_only_expected_dialog_and_sender(self):
        result = validate_message_payload(make_body(), allowed_chat_id=CHAT_ID, allowed_sender=SENDER)
        self.assertEqual(result["sender"], SENDER)
        self.assertIn("Математика", result["text"])

    def test_rejects_other_dialog_or_sender(self):
        for overrides in ({"chat_id": "other-chat"}, {"sender": "another-bot"}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(IngestRejected):
                    validate_message_payload(make_body(**overrides),
                                              allowed_chat_id=CHAT_ID, allowed_sender=SENDER)

    def test_rejects_extra_fields_and_non_text_payload(self):
        with self.assertRaises(IngestRejected):
            validate_message_payload(make_body(extra="unexpected"),
                                     allowed_chat_id=CHAT_ID, allowed_sender=SENDER)
        with self.assertRaises(IngestRejected):
            validate_message_payload(make_body(text=""),
                                     allowed_chat_id=CHAT_ID, allowed_sender=SENDER)


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []
        async def collect(message):
            self.received.append(message)
        self.client = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, on_message=collect
        )))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_health_does_not_expose_secrets(self):
        response = await self.client.get("/health")
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data, {"status": "ok", "max_source_configured": True})
        self.assertNotIn(SECRET, await response.text())

    async def test_ingest_accepts_signed_allowlisted_message_once(self):
        body = make_body()
        headers = signed_headers(body)
        response = await self.client.post("/ingest/max", data=body, headers=headers)
        self.assertEqual(response.status, 202)
        self.assertEqual(len(self.received), 1)
        replay = await self.client.post("/ingest/max", data=body, headers=headers)
        self.assertEqual(replay.status, 409)
        self.assertEqual(len(self.received), 1)

    async def test_ingest_rejects_invalid_signature_and_wrong_chat(self):
        body = make_body()
        headers = signed_headers(body)
        headers["X-Ingest-Signature"] = "sha256=" + "0" * 64
        response = await self.client.post("/ingest/max", data=body, headers=headers)
        self.assertEqual(response.status, 401)

        other_body = make_body(chat_id="other-chat")
        response = await self.client.post("/ingest/max", data=other_body,
                                          headers=signed_headers(other_body, nonce="nonce_2234567890123456"))
        self.assertEqual(response.status, 403)
        self.assertEqual(self.received, [])

    async def test_ingest_fails_closed_without_processor(self):
        await self.client.close()
        self.client = TestClient(TestServer(create_app(secret=SECRET, allowed_chat_id=CHAT_ID)))
        await self.client.start_server()
        body = make_body()
        response = await self.client.post("/ingest/max", data=body, headers=signed_headers(body))
        self.assertEqual(response.status, 503)


if __name__ == "__main__":
    unittest.main()
