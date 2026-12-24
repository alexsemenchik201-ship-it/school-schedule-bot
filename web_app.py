"""Secure Telegram-authenticated web interface for school schedules."""
import base64
import hashlib
import hmac
import json
import re
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse
from aiohttp import web

SESSION_COOKIE = "school_web_session"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
LOGIN_MAX_AGE_SECONDS = 10 * 60
MAX_JSON_BODY_BYTES = 4096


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
                          "exp": issued + SESSION_TTL_SECONDS},
                         separators=(",", ":"), sort_keys=True).encode()
    encoded = _b64e(payload)
    signature = hmac.new(_session_key(bot_token), encoded.encode("ascii"),
                          hashlib.sha256).digest()
    return encoded + "." + _b64e(signature)


def verify_session_token(token, bot_token, now=None):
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
        current = int(time.time() if now is None else now)
        if (isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0
                or not isinstance(issued, int) or isinstance(issued, bool)
                or not isinstance(expires, int) or isinstance(expires, bool)
                or issued > current + 60 or expires <= current
                or expires - issued != SESSION_TTL_SECONDS):
            return None
        return user_id
    except (ValueError, TypeError, KeyError, UnicodeError):
        return None


def verify_telegram_login(data, bot_token, now=None):
    """Verify Telegram Login Widget HMAC and reject stale/replayed login payloads."""
    if not isinstance(data, dict):
        return None
    supplied = data.get("hash")
    if not isinstance(supplied, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", supplied):
        return None
    try:
        user_id = int(data["id"])
        auth_date = int(data["auth_date"])
        if user_id <= 0 or str(user_id) != str(data["id"]):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    current = int(time.time() if now is None else now)
    if current - auth_date < -60 or current - auth_date > LOGIN_MAX_AGE_SECONDS:
        return None
    fields = {k: v for k, v in data.items()
              if k != "hash" and isinstance(v, (str, int)) and not isinstance(v, bool)}
    check = "\n".join(k + "=" + str(fields[k]) for k in sorted(fields))
    secret = hashlib.sha256(bot_token.encode("utf-8")).digest()
    expected = hmac.new(secret, check.encode("utf-8"), hashlib.sha256).hexdigest()
    return user_id if hmac.compare_digest(expected, supplied.lower()) else None


def _valid_origin(request, public_base_url):
    expected, actual = urlparse(public_base_url), urlparse(request.headers.get("Origin", ""))
    return bool(expected.scheme == "https" and expected.netloc
                and actual.scheme == expected.scheme and actual.netloc == expected.netloc
                and not actual.path and not actual.params and not actual.query and not actual.fragment)


def register_web_routes(app, *, bot_token, bot_username, public_base_url,
                        get_feed_token, build_calendar_url, get_user_schedules):
    web_dir = Path(__file__).resolve().parent / "web"
    secure_cookie = urlparse(public_base_url).scheme == "https"

    async def index(request):
        page = (web_dir / "index.html").read_text(encoding="utf-8")
        page = page.replace("__BOT_USERNAME__", bot_username)
        response = web.Response(text=page, content_type="text/html", charset="utf-8")
        response.headers.update({
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' https://telegram.org; "
                "style-src 'self'; img-src 'self' https: data:; connect-src 'self'; "
                "frame-src https://oauth.telegram.org; base-uri 'self'; "
                "form-action 'self'; frame-ancestors 'none'"
            ),
        })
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
        user_id = verify_telegram_login(data, bot_token)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Telegram login could not be verified")
        await get_feed_token(user_id)
        response = web.json_response({"ok": True})
        response.set_cookie(SESSION_COOKIE, create_session_token(user_id, bot_token),
                            max_age=SESSION_TTL_SECONDS, httponly=True,
                            secure=secure_cookie, samesite="Lax", path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    def current_user(request):
        return verify_session_token(request.cookies.get(SESSION_COOKIE, ""), bot_token)

    async def me(request):
        user_id = current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        response = web.json_response({"user_id": user_id})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def schedule(request):
        user_id = current_user(request)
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
        user_id = current_user(request)
        if user_id is None:
            raise web.HTTPUnauthorized(text="Login required")
        token = await get_feed_token(user_id)
        response = web.json_response({"url": build_calendar_url(token)})
        response.headers["Cache-Control"] = "no-store"
        return response

    async def logout(request):
        if not _valid_origin(request, public_base_url):
            raise web.HTTPForbidden(text="Invalid request origin")
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/", secure=secure_cookie,
                            httponly=True, samesite="Lax")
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
    app.router.add_post("/auth/telegram", telegram_auth)
    app.router.add_post("/auth/logout", logout)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/schedule", schedule)
    app.router.add_get("/api/calendar", calendar)
