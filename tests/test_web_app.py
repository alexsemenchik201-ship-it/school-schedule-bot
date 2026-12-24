"""Authentication tests for the web timetable."""
import hashlib
import hmac
import unittest

from web_app import (
    SESSION_TTL_SECONDS, create_session_token, verify_session_token,
    verify_telegram_login,
)

BOT_TOKEN = "123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"


def login_payload(auth_date=1_800_000_000):
    data = {"id": "12345", "first_name": "Test", "username": "student",
            "auth_date": str(auth_date)}
    check = "\n".join(k + "=" + data[k] for k in sorted(data))
    secret = hashlib.sha256(BOT_TOKEN.encode()).digest()
    data["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return data


class TelegramLoginTests(unittest.TestCase):
    def test_valid_signature(self):
        self.assertEqual(verify_telegram_login(
            login_payload(), BOT_TOKEN, now=1_800_000_100), 12345)

    def test_tampered_user_is_rejected(self):
        data = login_payload()
        data["id"] = "99999"
        self.assertIsNone(verify_telegram_login(data, BOT_TOKEN, now=1_800_000_100))

    def test_old_and_future_payloads_are_rejected(self):
        self.assertIsNone(verify_telegram_login(
            login_payload(1_700_000_000), BOT_TOKEN, now=1_800_000_100))
        self.assertIsNone(verify_telegram_login(
            login_payload(1_800_001_000), BOT_TOKEN, now=1_800_000_100))

    def test_bad_hash_and_id_are_rejected(self):
        data = login_payload()
        data["hash"] = "bad"
        self.assertIsNone(verify_telegram_login(data, BOT_TOKEN, now=1_800_000_100))
        data = login_payload()
        data["id"] = "12x"
        self.assertIsNone(verify_telegram_login(data, BOT_TOKEN, now=1_800_000_100))


class SessionTests(unittest.TestCase):
    def test_signed_session_and_expiry(self):
        token = create_session_token(98765, BOT_TOKEN, now=1_800_000_000)
        self.assertEqual(verify_session_token(token, BOT_TOKEN, now=1_800_000_001), 98765)
        self.assertIsNone(verify_session_token(
            token, BOT_TOKEN, now=1_800_000_000 + SESSION_TTL_SECONDS))

    def test_tampering_and_other_bot_secret_are_rejected(self):
        token = create_session_token(98765, BOT_TOKEN, now=1_800_000_000)
        self.assertIsNone(verify_session_token(token + "x", BOT_TOKEN, now=1_800_000_001))
        self.assertIsNone(verify_session_token(token, "other-secret", now=1_800_000_001))


if __name__ == "__main__":
    unittest.main()
