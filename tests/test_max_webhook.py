"""Tests for the official MAX Bot API webhook receiver."""
import json
import os
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from max_bridge.webhook_app import (
    SCHOOL_BOT_USERNAME,
    WebhookRejected,
    create_app,
    parse_max_update,
    verify_max_secret,
)

SECRET = "native-max-webhook-secret-at-least-32-bytes"
CHAT_ID = "group-chat-123"


def make_update(**overrides):
    update = {
        "update_type": "message_created",
        "timestamp": 1800000000,
        "message": {
            "recipient": {"chat_id": CHAT_ID, "chat_type": "chat"},
            "sender": {"user_id": 123, "username": SCHOOL_BOT_USERNAME},
            "body": {"mid": "message-1", "text": "Расписание\nМатематика"},
        },
    }
    update.update(overrides)
    return json.dumps(update, ensure_ascii=False).encode("utf-8")


class NativeWebhookParsingTests(unittest.TestCase):
    def test_secret_comparison(self):
        self.assertTrue(verify_max_secret(SECRET, SECRET))
        self.assertFalse(verify_max_secret("wrong", SECRET))
        self.assertFalse(verify_max_secret(None, SECRET))

    def test_extracts_only_allowlisted_group_message(self):
        parsed = parse_max_update(make_update(), allowed_chat_id=CHAT_ID)
        self.assertEqual(parsed, {
            "message_id": "message-1",
            "chat_id": CHAT_ID,
            "sender": SCHOOL_BOT_USERNAME,
            "text": "Расписание\nМатематика",
        })

    def test_ignores_other_event_chat_sender_and_channel(self):
        self.assertIsNone(parse_max_update(
            make_update(update_type="bot_started"), allowed_chat_id=CHAT_ID
        ))
        self.assertIsNone(parse_max_update(
            make_update(message={
                "recipient": {"chat_id": "other", "chat_type": "chat"},
                "sender": {"username": SCHOOL_BOT_USERNAME},
                "body": {"mid": "m2", "text": "x"},
            }), allowed_chat_id=CHAT_ID
        ))
        self.assertIsNone(parse_max_update(
            make_update(message={
                "recipient": {"chat_id": CHAT_ID, "chat_type": "channel"},
                "sender": {"username": SCHOOL_BOT_USERNAME},
                "body": {"mid": "m3", "text": "x"},
            }), allowed_chat_id=CHAT_ID
        ))
        self.assertIsNone(parse_max_update(
            make_update(message={
                "recipient": {"chat_id": CHAT_ID, "chat_type": "chat"},
                "sender": {"username": "someone-else"},
                "body": {"mid": "m4", "text": "x"},
            }), allowed_chat_id=CHAT_ID
        ))

    def test_normalizes_numeric_chat_id(self):
        update = json.loads(make_update())
        update["message"]["recipient"]["chat_id"] = 123456
        parsed = parse_max_update(
            json.dumps(update).encode("utf-8"), allowed_chat_id="123456"
        )
        self.assertEqual(parsed["chat_id"], "123456")

    def test_accepts_update_level_chat_id_and_rejects_conflict(self):
        update = json.loads(make_update())
        update["chat_id"] = CHAT_ID
        del update["message"]["recipient"]["chat_id"]
        parsed = parse_max_update(
            json.dumps(update).encode("utf-8"), allowed_chat_id=CHAT_ID
        )
        self.assertEqual(parsed["chat_id"], CHAT_ID)
        update["message"]["recipient"]["chat_id"] = "different-chat"
        with self.assertRaises(WebhookRejected):
            parse_max_update(
                json.dumps(update).encode("utf-8"), allowed_chat_id=CHAT_ID
            )

    def test_rejects_malformed_and_oversized_payloads(self):
        with self.assertRaises(WebhookRejected):
            parse_max_update(b"not-json", allowed_chat_id=CHAT_ID)
        with self.assertRaises(WebhookRejected):
            parse_max_update(b"x" * (16 * 1024 + 1), allowed_chat_id=CHAT_ID)


class NativeWebhookEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tempdir.name, "webhook.sqlite3")
        self.received = []

        async def collect(message):
            self.received.append(message)

        self.client = TestClient(TestServer(create_app(
            secret=SECRET,
            allowed_chat_id=CHAT_ID,
            on_message=collect,
            database_path=self.db_path,
        )))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.tempdir.cleanup()

    async def test_health_does_not_expose_secret(self):
        response = await self.client.get("/health")
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data, {
            "status": "ok", "processor_configured": True, "ingest_ready": True
        })
        self.assertNotIn(SECRET, await response.text())

    async def test_rejects_invalid_secret(self):
        response = await self.client.post(
            "/webhook/max", data=make_update(),
            headers={"X-Max-Bot-Api-Secret": "wrong"},
        )
        self.assertEqual(response.status, 401)
        self.assertEqual(self.received, [])

    async def test_accepts_allowlisted_message_once(self):
        headers = {"X-Max-Bot-Api-Secret": SECRET, "Content-Type": "application/json"}
        response = await self.client.post(
            "/webhook/max", data=make_update(), headers=headers
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"accepted": True})
        duplicate = await self.client.post(
            "/webhook/max", data=make_update(), headers=headers
        )
        self.assertEqual(await duplicate.json(), {"accepted": True, "duplicate": True})
        self.assertEqual(len(self.received), 1)

    async def test_ignores_unrelated_events(self):
        response = await self.client.post(
            "/webhook/max",
            data=make_update(update_type="bot_started"),
            headers={"X-Max-Bot-Api-Secret": SECRET, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"accepted": False, "ignored": True})
        self.assertEqual(self.received, [])

    async def test_valid_event_fails_closed_without_processor(self):
        await self.client.close()
        self.client = TestClient(TestServer(create_app(
            secret=SECRET,
            allowed_chat_id=CHAT_ID,
            database_path=self.db_path,
        )))
        await self.client.start_server()
        health = await self.client.get("/health")
        self.assertEqual((await health.json())["ingest_ready"], False)
        response = await self.client.post(
            "/webhook/max", data=make_update(),
            headers={"X-Max-Bot-Api-Secret": SECRET, "Content-Type": "application/json"},
        )
        self.assertEqual(response.status, 503)


if __name__ == "__main__":
    unittest.main()
