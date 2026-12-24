"""Telegram OIDC-authenticated web interface for school schedules."""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import time
import aiohttp
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlparse
from aiohttp import web

SESSION_COOKIE = "school_web_session"
NONCE_COOKIE = "telegram_login_nonce"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
LOGIN_MAX_AGE_SECONDS = 10 * 60
MAX_JSON_BODY_BYTES = 4096
JWKS_URL = "https://oauth.telegram.org/.well-known/jwks.json"
_jwks_cache = None
_jwks_expires_at = 0
_NONCE_TTL_SECONDS = 600
_USED_NONCES_MAX = 10000
_used_nonces = {}


def _consume_login_nonce(nonce, now=None):
    """Accept each issued nonce once, with bounded in-process replay tracking."""
    if not isinstance(nonce, str) or not nonce or len(nonce) > 128:
        return False
    current = time.monotonic() if now is None else now
    expired = [value for value, expires in _used_nonces.items() if expires <= current]
    for value in expired:
        _used_nonces.pop(value, None)
    if nonce in _used_nonces or len(_used_nonces) >= _USED_NONCES_MAX:
        return False
    _used_nonces[nonce] = current + _NONCE_TTL_SECONDS
    return True


def _b64e(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64d(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _session_key(bot_token):
    return hmac.new(hashlib.sha256(bot_token.encode()).digest(),
                    b"school-schedule-web-session-v1", hashlib.sha256).digest()


def create_session_token(user_id, bot_token, now=None):
    issued = int(time.time() if now is None else now)
    payload = json.dumps({"sub": int(user_id), "iat": issued,
                          "exp": issued + SESSION_TTL_SECONDS,
                          "sid": secrets.token_urlsafe(32)},
                         separators=(",", ":"), sort_keys=True).encode()
    encoded = _b64e(payload)
    signature = hmac.new(_session_key(bot_token), encoded.encode("ascii"),
                          hashlib.sha256).digest()
    return encoded + "." + _b64e(signature)


def verify_session_claims(token, bot_token, now=None):
    if not isinstance(token, str) or len(token) > 1024 or token.count(".") != 1:
        return None
    encoded, supplied = token.split(".", 1)
    try:
        expected = hmac.new(_session_key(bot_token), encoded.encode("ascii"),
                            hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _b64d(supplied)):
            return None
        payload = json.loads(_b64d(encoded).decode("utf-8"))
        user_id, issued, expires = payload["sub"], payload["iat"], payload["exp"]
        session_id = payload["sid"]
        current = int(time.time() if now is None else now)
        if (isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0
                or not isinstance(issued, int) or isinstance(issued, bool)
                or not isinstance(expires, int) or isinstance(expires, bool)
                or issued > current + 60 or expires <= current
                or expires - issued != SESSION_TTL_SECONDS
                or not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", session_id)):
            return None
        return {"user_id": user_id, "session_id": session_id, "expires_at": expires}
    except (ValueError, TypeError, KeyError, UnicodeError):
        return None


def verify_session_token(token, bot_token, now=None):
    claims = verify_session_claims(token, bot_token, now)
    return claims["user_id"] if claims else None


def verify_telegram_id_token(token, client_id, nonce, jwks, now=None):
    """Verify Telegram OIDC ID token signature, audience, issuer, time and nonce."""
    if not isinstance(token, str) or len(token) > 8192 or token.count(".") != 2:
        return None
    try:
        encoded_header, encoded_payload, encoded_signature = token.split(".")
        header = json.loads(_b64d(encoded_header).decode("utf-8"))
        claims = json.loads(_b64d(encoded_payload).decode("utf-8"))
        if header.get("alg") != "RS256" or not header.get("kid") or header.get("crit"):
            return None
        key = next((item for item in jwks.get("keys", [])
                    if item.get("kid") == header["kid"] and item.get("kty") == "RSA"
                    and item.get("use", "sig") == "sig"), None)
        if not key:
            return None
        modulus = int.from_bytes(_b64d(key["n"]), "big")
        exponent = int.from_bytes(_b64d(key["e"]), "big")
        signature = _b64d(encoded_signature)
        size = (modulus.bit_length() + 7) // 8
        signature_number = int.from_bytes(signature, "big")
        if len(signature) != size or signature_number >= modulus:
            return None
        signed = (encoded_header + "." + encoded_payload).encode("ascii")
        digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signed).digest()
        padding_size = size - len(digest_info) - 3
        if padding_size < 8:
            return None
        expected_encoded = b"\x00\x01" + (b"\xff" * padding_size) + b"\x00" + digest_info
        actual_encoded = pow(signature_number, exponent, modulus).to_bytes(size, "big")
        if not hmac.compare_digest(actual_encoded, expected_encoded):
            return None

        current = int(time.time() if now is None else now)
        audience = claims.get("aud")
        audience_ok = audience == client_id or (
            isinstance(audience, list) and client_id in audience
        )
        if (claims.get("iss") != "https://oauth.telegram.org" or not audience_ok
                or (isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client_id)
                or claims.get("nonce") != nonce):
            return None
        issued, expires = claims.get("iat"), claims.get("exp")
        if (not isinstance(issued, int) or isinstance(issued, bool)
                or not isinstance(expires, int) or isinstance(expires, bool)
                or issued > current + 60 or current - issued > LOGIN_MAX_AGE_SECONDS
                or expires <= current):
            return None
        raw_id = claims.get("id")
        user_id = int(raw_id)
        if user_id <= 0 or str(user_id) != str(raw_id) or not claims.get("sub"):
            return None
        return user_id
    except (ValueError, TypeError, KeyError, UnicodeError, StopIteration, OverflowError):
        return None



def verify_telegram_webapp_init_data(init_data, bot_token, now=None):
    """Verify Telegram Mini App initData using the bot-token HMAC scheme."""
    if not isinstance(init_data, str) or not init_data or len(init_data) > 8192:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=50)
        fields = {}
        for key, value in pairs:
            if not key or key in fields:
                return None
            fields[key] = value
        supplied_hash = fields.pop("hash", None)
        if not isinstance(supplied_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", supplied_hash):
            return None
        data_check_string = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, supplied_hash):
            return None
        auth_date = int(fields.get("auth_date", ""))
        current = int(time.time() if now is None else now)
        if auth_date > current + 30 or current - auth_date > 300:
            return None
        user = json.loads(fields.get("user", ""))
        if not isinstance(user, dict):
            return None
        user_id = user.get("id")
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return None
        return user_id
    except (ValueError, TypeError, UnicodeError):
        return None

async def _get_jwks():
    global _jwks_cache, _jwks_expires_at
    now = time.monotonic()
    if _jwks_cache and now < _jwks_expires_at:
        return _jwks_cache
    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(JWKS_URL) as response:
            response.raise_for_status()
            data = await response.json()
    if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
        raise RuntimeError("Telegram JWKS response is invalid")
    _jwks_cache = data
    _jwks_expires_at = now + 3600
    return data


def _valid_origin(request, public_base_url):
    expected, actual = urlparse(public_base_url), urlparse(request.headers.get("Origin", ""))
    return bool(expected.scheme == "https" and expected.netloc
                and actual.scheme == expected.scheme and actual.netloc == expected.netloc
                and not actual.path and not actual.params and not actual.query and not actual.fragment)


def register_web_routes(app, *, bot_token, client_id, public_base_url,
                        get_feed_token, build_calendar_url, get_user_schedules,
                        preview_schedule_import, preview_schedule_edit,
                        confirm_schedule_import, register_session,
                        is_session_active, revoke_session, revoke_all_sessions):
    web_dir = Path(__file__).resolve().parent / "web"
    secure_cookie = urlparse(public_base_url).scheme == "https"
    client_id = str(client_id or "").strip()
    if not re.fullmatch(r"\d{5,20}", client_id):
        client_id = ""

    async def attach_session(response, user_id):
        token = create_session_token(user_id, bot_token)
        claims = verify_session_claims(token, bot_token)
        await register_session(user_id, claims["session_id"], claims["expires_at"])
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS,
                            httponly=True, secure=secure_cookie,
                            samesite="Lax", path="/")

    async def index(request):
        nonce = secrets.token_urlsafe(32)
        page = (web_dir / "index.html").read_text(encoding="utf-8")
        page = page.replace("__TELEGRAM_CLIENT_ID__", html.escape(client_id, quote=True))
        page = page.replace("__TELEGRAM_NONCE__", html.escape(nonce, quote=True))
        response = web.Response(text=page, content_type="text/html", charset="utf-8")
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' https://oauth.telegram.org https://telegram.org; "
                "style-src 'self'; img-src 'self' https: data:; "
                "connect-src 'self' https://oauth.telegram.org; "
                "frame-src https://oauth.telegram.org; base-uri 'self'; "
                "form-action 'self'; frame-ancestors 'none'"
            ),
        })
        response.set_cookie(NONCE_COOKIE, nonce, max_age=600, httponly=True,
                            secure=secure_cookie, samesite="Lax", path="/")
        return response


    async def telegram_webapp_auth(request):
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="JSON required")
        raw = await request.read()
        if len(raw) > 12 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=12 * 1024, actual_size=len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid login data")
        init_data = data.get("init_data") if isinstance(data, dict) else None
        user_id = verify_telegram_webapp_init_data(init_data, bot_token)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Telegram Mini App identity could not be verified")
        await get_feed_token(user_id)
        response = web.json_response({"ok": True})
        await attach_session(response, user_id)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def telegram_auth(request):
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="JSON required")
        raw = await request.read()
        if len(raw) > MAX_JSON_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_JSON_BODY_BYTES, actual_size=len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid login data")
        if not client_id:
            raise web.HTTPServiceUnavailable(text="Telegram Login is not configured")
        nonce = request.cookies.get(NONCE_COOKIE, "")
        id_token = data.get("id_token") if isinstance(data, dict) else None
        if not nonce or not isinstance(id_token, str):
            raise web.HTTPUnauthorized(text="Login session expired")
        try:
            jwks = await _get_jwks()
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError):
            raise web.HTTPServiceUnavailable(text="Telegram authentication is temporarily unavailable")
        user_id = verify_telegram_id_token(id_token, client_id, nonce, jwks)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Telegram identity could not be verified")
        if not _consume_login_nonce(nonce):
            raise web.HTTPUnauthorized(text="Login session expired. Refresh the page and try again.")
        await get_feed_token(user_id)
        response = web.json_response({"ok": True})
        await attach_session(response, user_id)
        response.del_cookie(NONCE_COOKIE, path="/", secure=secure_cookie,
                            httponly=True, samesite="Lax")
        response.headers["Cache-Control"] = "no-store"
        return response

    async def current_user(request):
        claims = verify_session_claims(request.cookies.get(SESSION_COOKIE, ""), bot_token)
        if claims is None or not await is_session_active(claims["session_id"], claims["user_id"]):
            return None
        return claims["user_id"]

    async def me(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        response = web.json_response({"user_id": user_id})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def schedule(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        today = date.today()
        try:
            start = date.fromisoformat(request.query.get("from", today.isoformat()))
            end = date.fromisoformat(request.query.get("to", (today + timedelta(days=6)).isoformat()))
        except ValueError:
            raise web.HTTPBadRequest(text="Dates must use YYYY-MM-DD")
        if end < start or (end - start).days > 35:
            raise web.HTTPBadRequest(text="Date range is limited to 36 days")
        rows = await get_user_schedules(user_id)
        days = [{"date": day, "lessons": lessons, "updated_at": updated}
                for day, lessons, updated in rows if start.isoformat() <= day <= end.isoformat()]
        response = web.json_response({"days": days, "from": start.isoformat(), "to": end.isoformat()})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def calendar(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        token = await get_feed_token(user_id)
        response = web.json_response({"url": build_calendar_url(token)})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def logout(request):
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        claims = verify_session_claims(request.cookies.get(SESSION_COOKIE, ""), bot_token)
        if claims:
            await revoke_session(claims["session_id"])
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/", secure=secure_cookie,
                            httponly=True, samesite="Lax")
        response.headers["Cache-Control"] = "no-store"
        return response

    async def logout_all(request):
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        await revoke_all_sessions(user_id)
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/", secure=secure_cookie,
                            httponly=True, samesite="Lax")
        response.headers["Cache-Control"] = "no-store"
        return response


    async def import_preview(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="JSON required")
        raw = await request.read()
        if len(raw) > 16 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024, actual_size=len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid import data")
        text_value = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text_value, str):
            raise web.HTTPBadRequest(text="Schedule text is required")
        try:
            result = await preview_schedule_import(user_id, text_value)
        except ValueError as exc:
            raise web.HTTPBadRequest(text="Не удалось проверить расписание. Проверь данные и попробуй ещё раз.")
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store"
        return response


    async def edit_preview(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="JSON required")
        raw = await request.read()
        if len(raw) > 16 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024, actual_size=len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid edit data")
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="Edit data is required")
        day_key, lessons = data.get("date"), data.get("lessons")
        try:
            result = await preview_schedule_edit(user_id, day_key, lessons)
        except ValueError as exc:
            raise web.HTTPBadRequest(text="Не удалось проверить изменения. Проверь дату и данные уроков, затем попробуй ещё раз.")
        response = web.json_response(result)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def import_confirm(request):
        user_id = await current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        if request.content_type != "application/json":
            raise web.HTTPBadRequest(text="JSON required")
        raw = await request.read()
        if len(raw) > MAX_JSON_BODY_BYTES:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_JSON_BODY_BYTES, actual_size=len(raw))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid confirmation data")
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str):
            raise web.HTTPBadRequest(text="Draft token is required")
        try:
            result = await confirm_schedule_import(user_id, token)
        except ValueError as exc:
            raise web.HTTPBadRequest(text="Не удалось сохранить расписание. Обнови предварительный просмотр и попробуй ещё раз.")
        response = web.json_response({"ok": True, **result})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def service_worker(request):
        response = web.FileResponse(web_dir / "assets" / "sw.js")
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response

    app.router.add_get("/", index)
    app.router.add_get("/app", index)
    app.router.add_get("/sw.js", service_worker)
    app.router.add_static("/assets/", str(web_dir / "assets"), show_index=False)
    app.router.add_post("/auth/webapp", telegram_webapp_auth)
    app.router.add_post("/auth/telegram", telegram_auth)
    app.router.add_post("/auth/logout", logout)
    app.router.add_post("/auth/logout-all", logout_all)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/schedule", schedule)
    app.router.add_get("/api/calendar", calendar)
    app.router.add_post("/api/import/preview", import_preview)
    app.router.add_post("/api/edit/preview", edit_preview)
    app.router.add_post("/api/import/confirm", import_confirm)
