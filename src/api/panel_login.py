"""Owner sign-in for the mail workspace."""
import asyncio
import base64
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
DESIGN = Path(__file__).resolve().parents[2] / "design"
# Before sign-in only the logo and tab icon are public assets. Embed the same stylesheet in both steps.
LOGIN_STYLES = (DESIGN / "panel-login.css").read_text("utf-8")
LOGIN_PAGE = Template((DESIGN / "panel-login.html").read_text("utf-8"))
TOTP_PAGE = Template((DESIGN / "panel-totp.html").read_text("utf-8"))


def destination(value: str) -> str:
    if THREAD_PATH.fullmatch(value) and int(value.rsplit("/", 1)[1]) <= 2147483647:
        return value
    return "/"


def valid_credentials(username: str, password: str) -> bool:
    valid_user = hmac.compare_digest(username.encode(), settings.app_auth_username.encode())
    if settings.app_setup_key.get_secret_value():
        from src.mail.setup_owner import matches
        return matches(password, settings.app_auth_password.get_secret_value()) and valid_user
    valid_password = hmac.compare_digest(password.encode(), settings.app_auth_password.get_secret_value().encode())
    return valid_user and valid_password


_password_slots = asyncio.Semaphore(2)


async def check_credentials(username: str, password: str) -> bool:
    if not settings.app_setup_key.get_secret_value():
        return valid_credentials(username, password)
    async with _password_slots:
        return await asyncio.to_thread(valid_credentials, username, password)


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


def aima_key(key: str) -> str:
    # Keep all 32 digest bytes. Existing sessions stay hex. The label is
    # informational only and never grants privileges or changes the cookie.
    return "aima:" + base64.urlsafe_b64encode(bytes.fromhex(key)).decode("ascii")


def stored_keys(request: Request) -> tuple[str, ...]:
    key = session_digest(request)
    return (key, aima_key(key)) if key else ()


async def signed_in(request: Request) -> bool:
    keys = stored_keys(request)
    if not keys:
        return False
    async with AsyncSessionLocal() as db:
        expires = await db.scalar(select(PanelSession.expires_at).where(PanelSession.digest.in_(keys)))
    return expires is not None and expires > time.time()


def render_step(template: Template, message: str, status: int, **fields) -> HTMLResponse:
    alert = f'<p id="login-error" role="alert">{escape(message)}</p>' if message else ""
    error_attrs = 'aria-describedby="login-error"' if message else ""
    if status == 401:
        error_attrs += ' aria-invalid="true"'
    html = template.substitute(styles=LOGIN_STYLES, alert=alert, error_attrs=error_attrs, **fields)
    return HTMLResponse(html, status_code=status)


def login_page(target: str, message: str = "", status: int = 200):
    two_steps = settings.panel_totp_enabled
    hint = "После входа откроется выбранная ветка." if target != "/" else "Введите логин и пароль от почтовой панели."
    return render_step(LOGIN_PAGE, message, status, target=escape(target, quote=True), hint=hint,
                       step='<small class="step">Шаг 1 из 2</small>' if two_steps else "",
                       submit="Продолжить" if two_steps else "Войти")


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
    if not await check_credentials(fields["username"][0], fields["password"][0]):
        return login_page(target, "Неверный логин или пароль. Попробуйте ещё раз.", 401)
    now = int(time.time())
    async with AsyncSessionLocal.begin() as db:
        if settings.panel_totp_enabled:
            challenge = await panel_totp.issue(db, target, digest, now)
            return challenge_page(challenge, target)
        return await grant_session(db, request, target, now)


def challenge_page(challenge: str, target: str, message: str = "", status: int = 200):
    restart = "/login?" + urlencode({"next": target})
    hint = "Введите шесть цифр из Google Authenticator."
    if target != "/":
        hint += " После входа откроется выбранная ветка."
    return render_step(TOTP_PAGE, message, status, challenge=escape(challenge, quote=True),
                       restart=escape(restart, quote=True), hint=hint,
                       submit="Открыть ветку" if target != "/" else "Войти")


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
    previous = stored_keys(request)
    await db.execute(delete(PanelSession).where(
        (PanelSession.expires_at <= now) | PanelSession.digest.in_(previous)))
    key = digest(token)
    if request.headers.get("x-community-client") == "aima":
        key = aima_key(key)
    db.add(PanelSession(digest=key, expires_at=now + LIFETIME))
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(COOKIE, token, max_age=LIFETIME, secure=True, httponly=True, samesite="lax", path="/")
    return response


async def logout(request: Request):
    if request.method != "POST":
        return Response(status_code=405, headers={"Allow": "POST"})
    keys = stored_keys(request)
    if keys:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(delete(PanelSession).where(PanelSession.digest.in_(keys)))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="lax")
    return response
