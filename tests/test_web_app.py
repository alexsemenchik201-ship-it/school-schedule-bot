"""Authentication tests for the Telegram OIDC web login."""
import base64
import hashlib
import hmac
import json
import unittest
import time
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from web_app import (
    SESSION_COOKIE, SESSION_TTL_SECONDS, create_session_token, verify_session_token, verify_session_claims,
    verify_telegram_id_token, verify_telegram_webapp_init_data, register_web_routes, _consume_login_nonce,
)

BOT_TOKEN = "123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"
N = int("f47a9e1ae36ee1b886648a1083a63dbef25f5ad5bc231add266c6638bbf410690e07bdb738d1288fc83a0e3900c0afe22177e19af288c76d4bd0dbde94172cf4fb125494c45251e7348d631c91d19d680cd220f8e7bba50238a158000ca2fbfc55bd0ad08b007ddccc831fd2dc0c298ec35aeb800cd59a631ae78d46a36eac89a6346f93aca5cb367bfe492250d9eb5c286d4c2b0997f114f61ab3692ec0adb3e2f3401926ca7f06f8bf3312090d8622e30b5e68568e75c2a860b98ed28fef6afece89b8fdc0695ff6a95f7a6b23d462f48e4e8768078440071658afcd838bb99aa8fb677d9babf1a35bff8f99af0839c433dc52f657c5a4c184008a7a34da53", 16)
D = int("60928f21cff55cf4a721cfe7f619150af872f24ebba2a259f973986d90d1382a4780875079012624a5d3490afb612219115f699eeb6f5c57b03b309f1ba08c01b9abe3fd600fa48ad01789af1f6acde2ec2d9518bd71421d3e817d61879c5a2db33099b507338a844dc4fe2d2cff20eb63ffe6470ecad1d1942f237f63cfb4176604fd9eb0a77878cb9e47c1e23bc41e620550554f434c4e6e32ac89aa9fda5f6e55da3b25eb26666a18124c65603177996996474a83cb4e9628350578f6b9cdc0df667c7628db989362177760cfc926ee82ce510af45dafcaf2b900c07ab9cd4fbf6457064eb457e91553acce7b76ebdf79e74358c9cc38d3903ebd0c47b301", 16)
E = 65537
CLIENT_ID = "123456789"
NOW = 1_800_000_000
NONCE = "test-nonce"


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def make_id_token(claim_changes=None, header_changes=None):
    header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
    claims = {
        "iss": "https://oauth.telegram.org", "aud": CLIENT_ID,
        "sub": "telegram-subject", "id": 12345, "iat": NOW,
        "exp": NOW + 3600, "nonce": NONCE,
    }
    claims.update(claim_changes or {})
    header.update(header_changes or {})
    signing_input = b64(json.dumps(header, separators=(",", ":")).encode()) + "." + b64(
        json.dumps(claims, separators=(",", ":")).encode()
    )
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signing_input.encode()).digest()
    size = (N.bit_length() + 7) // 8
    padding = b"\xff" * (size - len(digest_info) - 3)
    encoded = b"\x00\x01" + padding + b"\x00" + digest_info
    signature = pow(int.from_bytes(encoded, "big"), D, N).to_bytes(size, "big")
    return signing_input + "." + b64(signature)


JWKS = {"keys": [{"kid": "test-key", "kty": "RSA", "use": "sig",
                  "n": b64(N.to_bytes((N.bit_length()+7)//8, "big")),
                  "e": b64(E.to_bytes(3, "big"))}]}



def make_init_data(user_id=12345, auth_date=NOW, token=BOT_TOKEN):
    fields = {"auth_date": str(auth_date), "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":"))}
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    from urllib.parse import urlencode
    return urlencode(fields)


class TelegramWebAppInitDataTests(unittest.TestCase):
    def test_accepts_valid_init_data(self):
        self.assertEqual(verify_telegram_webapp_init_data(make_init_data(), BOT_TOKEN, now=NOW), 12345)

    def test_rejects_tampered_or_stale_init_data(self):
        valid = make_init_data()
        self.assertIsNone(verify_telegram_webapp_init_data(valid.replace("first_name", "last_name"), BOT_TOKEN, now=NOW))
        self.assertIsNone(verify_telegram_webapp_init_data(make_init_data(auth_date=NOW - 301), BOT_TOKEN, now=NOW))

    def test_rejects_wrong_bot_token_and_invalid_user(self):
        self.assertIsNone(verify_telegram_webapp_init_data(make_init_data(), "different-token", now=NOW))
        self.assertIsNone(verify_telegram_webapp_init_data(make_init_data(user_id=0), BOT_TOKEN, now=NOW))


class TelegramOIDCTests(unittest.TestCase):
    def test_login_nonce_is_single_use_and_expires(self):
        self.assertTrue(_consume_login_nonce("nonce-test-a", now=100))
        self.assertFalse(_consume_login_nonce("nonce-test-a", now=101))
        self.assertTrue(_consume_login_nonce("nonce-test-b", now=100))
        self.assertTrue(_consume_login_nonce("nonce-test-a", now=701))

    def verify(self, token=None, nonce=NONCE, now=NOW):
        return verify_telegram_id_token(token or make_id_token(), CLIENT_ID, nonce, JWKS, now)

    def test_accepts_valid_signed_id_token(self):
        self.assertEqual(self.verify(), 12345)

    def test_rejects_wrong_nonce_audience_and_issuer(self):
        self.assertIsNone(self.verify(nonce="other"))
        self.assertIsNone(self.verify(make_id_token({"aud": "wrong"})))
        self.assertIsNone(self.verify(make_id_token({"iss": "https://attacker.example"})))

    def test_rejects_expired_and_stale_tokens(self):
        self.assertIsNone(self.verify(make_id_token({"exp": NOW - 1})))
        self.assertIsNone(self.verify(make_id_token({"iat": NOW - 1000})))

    def test_rejects_modified_signature_and_unsupported_algorithm(self):
        token = make_id_token()
        self.assertIsNone(self.verify(token[:-2] + "aa"))
        self.assertIsNone(self.verify(make_id_token(header_changes={"alg": "none"})))

    def test_rejects_missing_or_invalid_telegram_user_id(self):
        self.assertIsNone(self.verify(make_id_token({"id": "12x"})))
        self.assertIsNone(self.verify(make_id_token({"id": 0})))


class SessionTests(unittest.TestCase):
    def test_signed_session_and_expiry(self):
        token = create_session_token(98765, BOT_TOKEN, now=NOW)
        self.assertEqual(verify_session_token(token, BOT_TOKEN, now=NOW + 1), 98765)
        self.assertIsNone(verify_session_token(token, BOT_TOKEN, now=NOW + SESSION_TTL_SECONDS))

    def test_tampering_and_other_bot_secret_are_rejected(self):
        token = create_session_token(98765, BOT_TOKEN, now=NOW)
        self.assertIsNone(verify_session_token(token + "x", BOT_TOKEN, now=NOW + 1))
        self.assertIsNone(verify_session_token(token, "other-secret", now=NOW + 1))




class WebImportRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.preview_calls = []
        self.confirm_calls = []
        self.edit_calls = []
        self.revoked_sessions = set()
        self.registered_sessions = []
        self.revoked_users = []

        async def register_session(user_id, session_id, expires_at):
            self.registered_sessions.append((user_id, session_id, expires_at))

        async def is_session_active(session_id, user_id):
            return session_id not in self.revoked_sessions

        async def revoke_session(session_id):
            self.revoked_sessions.add(session_id)

        async def revoke_all_sessions(user_id):
            self.revoked_users.append(user_id)
            claims = verify_session_claims(self.cookie, BOT_TOKEN)
            self.revoked_sessions.add(claims["session_id"])

        async def get_feed_token(user_id):
            return "x" * 43

        async def get_user_schedules(user_id):
            return []

        async def preview(user_id, text):
            self.preview_calls.append((user_id, text))
            return {"token": "draft_token_123456789012345678901234567890",
                    "mode": "day", "days": [], "total_lessons": 1}

        async def preview_edit(user_id, day_key, lessons):
            self.edit_calls.append((user_id, day_key, lessons))
            return {"token": "draft_token_123456789012345678901234567890",
                    "mode": "edit", "days": [], "total_lessons": len(lessons)}

        async def confirm(user_id, token):
            self.confirm_calls.append((user_id, token))
            return {"days_saved": 1, "lessons_saved": 1}

        app = web.Application()
        register_web_routes(
            app, bot_token=BOT_TOKEN, client_id=CLIENT_ID,
            public_base_url="https://school.example",
            get_feed_token=get_feed_token,
            build_calendar_url=lambda token: "https://school.example/calendar.ics?token=" + token,
            get_user_schedules=get_user_schedules,
            preview_schedule_import=preview,
            preview_schedule_edit=preview_edit,
            confirm_schedule_import=confirm,
            register_session=register_session,
            is_session_active=is_session_active,
            revoke_session=revoke_session,
            revoke_all_sessions=revoke_all_sessions,
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.cookie = create_session_token(24680, BOT_TOKEN)
        self.headers = {
            "Cookie": SESSION_COOKIE + "=" + self.cookie,
            "Origin": "https://school.example",
        }

    async def asyncTearDown(self):
        await self.client.close()


    async def test_webapp_auth_creates_session_for_verified_telegram_user(self):
        response = await self.client.post("/auth/webapp", json={"init_data": make_init_data(user_id=13579, auth_date=int(time.time()))}, headers={"Origin": "https://school.example"})
        self.assertEqual(response.status, 200)
        from web_app import verify_session_token
        self.assertEqual(verify_session_token(response.cookies[SESSION_COOKIE].value, BOT_TOKEN), 13579)
        self.assertEqual(self.registered_sessions[-1][0], 13579)
        session_cookie = response.cookies[SESSION_COOKIE]
        self.assertTrue(session_cookie["httponly"])
        self.assertTrue(session_cookie["secure"])
        self.assertEqual(session_cookie["samesite"], "Lax")
        self.assertEqual(session_cookie["path"], "/")

    async def test_logout_rejects_cross_origin_request(self):
        response = await self.client.post(
            "/auth/logout",
            headers={"Cookie": SESSION_COOKIE + "=" + self.cookie,
                     "Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status, 403)
        self.assertFalse(self.revoked_sessions)

    async def test_logout_all_rejects_cross_origin_request(self):
        response = await self.client.post(
            "/auth/logout-all",
            headers={"Cookie": SESSION_COOKIE + "=" + self.cookie,
                     "Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status, 403)
        self.assertFalse(self.revoked_users)

    async def test_logout_revokes_server_side_session(self):
        claims = verify_session_claims(self.cookie, BOT_TOKEN)
        response = await self.client.post("/auth/logout", headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertIn(claims["session_id"], self.revoked_sessions)
        denied = await self.client.get("/api/me", headers={"Cookie": SESSION_COOKIE + "=" + self.cookie})
        self.assertEqual(denied.status, 401)

    async def test_logout_all_revokes_all_user_sessions(self):
        response = await self.client.post("/auth/logout-all", headers=self.headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(self.revoked_users, [24680])
        denied = await self.client.get("/api/me", headers={"Cookie": SESSION_COOKIE + "=" + self.cookie})
        self.assertEqual(denied.status, 401)

    async def test_webapp_auth_rejects_invalid_origin_and_tampering(self):
        denied = await self.client.post("/auth/webapp", json={"init_data": make_init_data(auth_date=int(time.time()))}, headers={"Origin": "https://attacker.example"})
        self.assertEqual(denied.status, 403)
        invalid = await self.client.post("/auth/webapp", json={"init_data": make_init_data(auth_date=int(time.time())).replace("auth_date", "auth_day")}, headers={"Origin": "https://school.example"})
        self.assertEqual(invalid.status, 401)

    async def test_preview_requires_authenticated_same_origin_user(self):
        response = await self.client.post(
            "/api/import/preview", json={"text": "15.12.2026\\n08:00 Математика"},
            headers=self.headers,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.preview_calls[0][0], 24680)
        self.assertIn("Математика", self.preview_calls[0][1])

        denied = await self.client.post(
            "/api/import/preview", json={"text": "x"},
            headers={"Origin": "https://attacker.example"},
        )
        self.assertEqual(denied.status, 401)

    async def test_confirm_is_bound_to_authenticated_user(self):
        response = await self.client.post(
            "/api/import/confirm", json={"token": "draft_token_123456789012345678901234567890"},
            headers=self.headers,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.confirm_calls[0][0], 24680)


    async def test_edit_preview_uses_authenticated_user_identity(self):
        response = await self.client.post(
            "/api/edit/preview",
            json={"date": "2026-12-24", "lessons": [{"start": "08:00", "end": "08:40", "subject": "Математика"}]},
            headers=self.headers,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(self.edit_calls[0][0], 24680)
        self.assertEqual(self.edit_calls[0][1], "2026-12-24")

    async def test_import_endpoints_reject_cross_origin_requests(self):
        response = await self.client.post(
            "/api/import/confirm", json={"token": "draft_token_123456789012345678901234567890"},
            headers={"Cookie": SESSION_COOKIE + "=" + self.cookie,
                     "Origin": "https://attacker.example"},
        )
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    unittest.main()


class SchedulePdfExportUiTests(unittest.TestCase):
    def test_dashboard_exposes_pdf_export(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        html = (root / "web" / "index.html").read_text(encoding="utf-8")
        js = (root / "web" / "assets" / "app.js").read_text(encoding="utf-8")
        css = (root / "web" / "assets" / "app.css").read_text(encoding="utf-8")
        self.assertIn('id="export-pdf"', html)
        self.assertIn("window.print()", js)
        self.assertIn("@media print", css)
        self.assertIn(".schedule", css)
