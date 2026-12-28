"""Security regression tests for the isolated MAX schedule ingress."""
import hashlib
import hmac
import json
import os
import tempfile
import unittest
import time

from aiohttp.test_utils import TestClient, TestServer

from max_bridge import app as app_module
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
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tempdir.name, "ingest.sqlite3")
        self.received = []

        async def collect(message):
            self.received.append(message)

        self.collect = collect
        self.client = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, on_message=self.collect,
            database_path=self.db_path,
        )))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tempdir.cleanup()

    async def test_ingest_closes_all_sqlite_connections(self):
        opened = []
        original_connect = app_module._connect

        def tracking_connect(path):
            connection = original_connect(path)
            opened.append(connection)
            return connection

        app_module._connect = tracking_connect
        try:
            body = make_body()
            response = await self.client.post(
                "/ingest/max", data=body, headers=signed_headers(body)
            )
            self.assertEqual(response.status, 202)
        finally:
            app_module._connect = original_connect

        self.assertGreaterEqual(len(opened), 2)
        for connection in opened:
            with self.assertRaises(Exception):
                connection.execute("SELECT 1")

    async def test_health_reports_processor_state_without_secrets(self):
        response = await self.client.get("/health")
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data, {
            "status": "ok", "processor_configured": True, "ingest_ready": True
        })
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

    async def test_duplicate_message_id_rejected_even_with_new_nonce(self):
        body = make_body()
        first = await self.client.post("/ingest/max", data=body, headers=signed_headers(body))
        self.assertEqual(first.status, 202)
        replay = await self.client.post(
            "/ingest/max", data=body,
            headers=signed_headers(body, nonce="nonce_2234567890123456"),
        )
        self.assertEqual(replay.status, 409)
        self.assertEqual(len(self.received), 1)

    async def test_replay_and_message_id_survive_app_restart(self):
        body = make_body()
        first = await self.client.post("/ingest/max", data=body, headers=signed_headers(body))
        self.assertEqual(first.status, 202)
        await self.client.close()

        restarted = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, on_message=self.collect,
            database_path=self.db_path,
        )))
        await restarted.start_server()
        try:
            same_nonce = await restarted.post("/ingest/max", data=body, headers=signed_headers(body))
            self.assertEqual(same_nonce.status, 409)
            new_nonce_same_message = await restarted.post(
                "/ingest/max", data=body,
                headers=signed_headers(body, nonce="nonce_3234567890123456"),
            )
            self.assertEqual(new_nonce_same_message.status, 409)
            self.assertEqual(len(self.received), 1)
        finally:
            await restarted.close()

    async def test_failed_processor_does_not_consume_request(self):
        await self.client.close()

        async def fail(_message):
            raise RuntimeError("temporary failure")

        failing = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, on_message=fail,
            database_path=self.db_path,
        )))
        await failing.start_server()
        body = make_body()
        try:
            response = await failing.post("/ingest/max", data=body, headers=signed_headers(body))
            self.assertEqual(response.status, 503)
        finally:
            await failing.close()

        retry_client = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, on_message=self.collect,
            database_path=self.db_path,
        )))
        await retry_client.start_server()
        try:
            retry = await retry_client.post("/ingest/max", data=body, headers=signed_headers(body))
            self.assertEqual(retry.status, 202)
            self.assertEqual(len(self.received), 1)
        finally:
            await retry_client.close()

    async def test_ingest_rejects_invalid_signature_and_wrong_chat(self):
        body = make_body()
        headers = signed_headers(body)
        headers["X-Ingest-Signature"] = "sha256=" + "0" * 64
        response = await self.client.post("/ingest/max", data=body, headers=headers)
        self.assertEqual(response.status, 401)

        other_body = make_body(chat_id="other-chat")
        response = await self.client.post("/ingest/max", data=other_body,
                                          headers=signed_headers(other_body, nonce="nonce_4234567890123456"))
        self.assertEqual(response.status, 403)
        self.assertEqual(self.received, [])

    async def test_ingest_fails_closed_without_processor_and_health_says_not_ready(self):
        await self.client.close()
        self.client = TestClient(TestServer(create_app(
            secret=SECRET, allowed_chat_id=CHAT_ID, database_path=self.db_path
        )))
        await self.client.start_server()
        health = await self.client.get("/health")
        self.assertEqual(await health.json(), {
            "status": "ok", "processor_configured": False, "ingest_ready": False
        })
        body = make_body()
        response = await self.client.post("/ingest/max", data=body, headers=signed_headers(body))
        self.assertEqual(response.status, 503)


if __name__ == "__main__":
    unittest.main()
