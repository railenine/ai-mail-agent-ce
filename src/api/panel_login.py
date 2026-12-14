"""Owner sign-in for the mail workspace."""
import hmac
import re
import secrets
import time
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import parse_qs, urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, select

from src.api import panel_totp
from src.config import settings
from src.db.panel_session import PanelSession
from src.db.session import AsyncSessionLocal

COOKIE = "__Host-panel_session"
LIFETIME = 30 * 24 * 3600
THREAD_PATH = re.compile(r"/mail/thread/[1-9][0-9]{0,9}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LOGIN_PAGE = Template((Path(__file__).resolve().parents[2] / "design/panel-login.html").read_text("utf-8"))
TOTP_PAGE = Template((Path(__file__).resolve().parents[2] / "design/panel-totp.html").read_text("utf-8"))


def destination(value: str) -> str:
    if THREAD_PATH.fullmatch(value) and int(value.rsplit("/", 1)[1]) <= 2147483647:
        return value
    return "/"


def valid_credentials(username: str, password: str) -> bool:
    valid_user = hmac.compare_digest(username.encode(), settings.app_auth_username.encode())
    valid_password = hmac.compare_digest(password.encode(), settings.app_auth_password.get_secret_value().encode())
    return valid_user and valid_password


def session_digest(request: Request) -> str | None:
    raw = request.cookies.get(COOKIE, "")
    return digest(raw) if TOKEN.fullmatch(raw) else None


def digest(raw: str) -> str:
    # Binding to the configured credentials invalidates issued sessions on rotation.
    key = settings.app_auth_password.get_secret_value().encode()
    message = ("panel-session/v1\0" + settings.app_auth_username + "\0" + raw).encode()
    if settings.panel_totp_enabled:
        message += b"\0totp\0" + settings.app_totp_secret.get_secret_value().encode()
    return hmac.digest(key, message, "sha256").hex()


async def signed_in(request: Request) -> bool:
    key = session_digest(request)
    if not key:
        return False
    async with AsyncSessionLocal() as db:
        expires = await db.scalar(select(PanelSession.expires_at).where(PanelSession.digest == key))
    return expires is not None and expires > time.time()


def login_page(target: str, message: str = "", status: int = 200):
    alert = f'<p class="error" role="alert">{message}</p>' if message else ""
    hint = "После входа откроется выбранная ветка." if target != "/" else "Введите данные вашей почтовой панели."
    return HTMLResponse(LOGIN_PAGE.substitute(target=escape(target, quote=True), alert=alert, hint=hint),
                        status_code=status)


async def login(request: Request):
    if request.method == "GET":
        target = destination(request.query_params.get("next", ""))
        if await signed_in(request):
            return RedirectResponse(target, status_code=303)
        return login_page(target)
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "GET, POST"})
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        return Response(status_code=415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            return Response(status_code=413)
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), max_num_fields=3, strict_parsing=True,
                          keep_blank_values=True, errors="strict")
    except ValueError:
        return Response(status_code=400)
    if any(len(values) != 1 for values in fields.values()):
        return Response(status_code=400)
    if set(fields) == {"challenge", "code"} and settings.panel_totp_enabled:
        return await verify_code(request, fields["challenge"][0], fields["code"][0])
    if set(fields) != {"username", "password", "next"}:
        return Response(status_code=400)
    target = destination(fields["next"][0])
    if not valid_credentials(fields["username"][0], fields["password"][0]):
        return login_page(target, "Неверный логин или пароль. Попробуйте ещё раз.", 401)
    now = int(time.time())
    async with AsyncSessionLocal.begin() as db:
        if settings.panel_totp_enabled:
            challenge = await panel_totp.issue(db, target, digest, now)
            return challenge_page(challenge, target)
        return await grant_session(db, request, target, now)


def challenge_page(challenge: str, target: str, message: str = "", status: int = 200):
    alert = f'<p class="error" role="alert">{message}</p>' if message else ""
    restart = "/login?" + urlencode({"next": target})
    return HTMLResponse(TOTP_PAGE.substitute(challenge=escape(challenge, quote=True), alert=alert,
                                             restart=escape(restart, quote=True)), status_code=status)


async def verify_code(request, raw, code):
    if not TOKEN.fullmatch(raw):
        return Response(status_code=400)
    now = int(time.time())
    async with AsyncSessionLocal.begin() as db:
        target, status = await panel_totp.verify(db, digest("challenge:" + raw),
                                                settings.app_totp_secret.get_secret_value(), code, now)
        if status == 410:
            # The original challenge may already have expired and been deleted. This
            # URL hint is for a new login only. Success always uses the stored target.
            retry_target = destination(request.query_params.get("next", ""))
            return login_page(retry_target, "Время подтверждения истекло. Введите логин и пароль снова.", status)
        if status == 429:
            response = login_page(target, "Слишком много попыток. Начните вход заново через пять минут.", status)
            response.headers["Retry-After"] = str(panel_totp.ATTEMPT_WINDOW)
            return response
        if status == 401:
            return challenge_page(raw, target, "Код не принят. Введите новый код из приложения.", status)
        return await grant_session(db, request, target, now)


async def grant_session(db, request, target, now):
    token = secrets.token_urlsafe(32)
    previous = session_digest(request)
    await db.execute(delete(PanelSession).where(
        (PanelSession.expires_at <= now) | (PanelSession.digest == previous)))
    db.add(PanelSession(digest=digest(token), expires_at=now + LIFETIME))
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(COOKIE, token, max_age=LIFETIME, secure=True, httponly=True, samesite="lax", path="/")
    return response


async def logout(request: Request):
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    key = session_digest(request)
    if key:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(delete(PanelSession).where(PanelSession.digest == key))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response
