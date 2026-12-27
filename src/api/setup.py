"""Browser setup for a fresh single-worker Community installation."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
import io
import hmac
import json
from pathlib import Path
import secrets
import shutil
import time

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from src.api import panel_login, panel_totp
from src.api.setup_checks import (
    Finish, HelperProbe, MailProbe, Problem, check_helper, check_incoming, check_outgoing, probe,
)
from src.config import settings
from src.db import AsyncSessionLocal, Email
from src.db.panel_session import PanelSession
from src.mail import hermes_learning as learning
from src.mail import setup_owner
from src.mail.import_policy import ImportPolicy, save_import_policy
from src.mail.owner_work_profile import read_owner_work_profile, save_owner_work_profile
from src.mail.sync_preferences import save_sync

router = APIRouter(include_in_schema=False)
COOKIE = "__Host-community_setup"
ASSETS = {"/static/" + filename for filename in (
    "setup.css", "setup.js", "mail-redesign.css", "hermes-core.svg", "mail-logo.svg", "mail-bird.svg")}
ACTIONS = {"unlock", "mail", "hermes", "totp", "verify", "finish"}
EMPTY = dict(folders=[], draftFolder="", delimiter=None)


def free_space():
    root = Path(settings.mail_storage_path).resolve()
    while not root.exists():
        root = root.parent
    return round(shutil.disk_usage(root).free / 1024**3, 2)


def fingerprint(value):
    return hmac.digest(settings.app_setup_key.get_secret_value().encode(),
                       json.dumps(value, sort_keys=True).encode(), "sha256")


def validate_code(code: str, now: int):
    issued, _, signature = code.partition("-")
    if len(issued) == 13 and issued.isascii() and issued.isdigit():
        key = bytes.fromhex(settings.app_setup_key.get_secret_value())
        mac = hmac.digest(key, ("community-setup/v1:" + issued).encode(), "sha256")
        if hmac.compare_digest(signature.encode(), base64.urlsafe_b64encode(mac[:18])):
            if 0 <= now - int(issued) < 7_200_000:
                return int(issued)
            raise Problem("Код истёк. Получите новый код на сервере.", "install")
    raise Problem("Неверный код установки. Проверьте код и повторите ввод.", "install")


@dataclass
class Session:
    expires: float = field(default_factory=lambda: time.monotonic() + 1800)
    seed: str = ""
    verified_step: int | None = None
    attempts: int = 0
    checks: dict = field(default_factory=dict)

    def remember(self, key, result):
        if len(self.checks) >= 20:
            self.checks.pop(next(iter(self.checks)))
        self.checks[key] = result

    def totp(self, code=None):
        if not self.seed:
            self.seed = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
        if code is not None:
            if self.attempts >= 5:
                raise Problem("Слишком много попыток. Откройте мастер заново.", "code", 429)
            self.attempts += 1
            step = panel_totp.matching_step(base64.b32decode(self.seed), code, int(time.time()))
            if step is None:
                raise Problem("Неверный код. Введите новый код из приложения.", "code")
            self.verified_step = max(step, self.verified_step or 0)
            return {"ok": True}
        import segno
        uri = "otpauth://totp/Community:Mail?secret=" + self.seed + "&issuer=Community"
        buf = io.BytesIO()
        segno.make(uri, micro=False).save(buf, kind="svg", scale=5, light="white")
        qr = "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
        return {"secret": self.seed, "qr": qr}

    async def mail(self, value):
        incoming = value.incoming()
        outgoing = value.outgoing() if value.only != "imap" else None
        ikey = fingerprint(incoming)
        skey = fingerprint((incoming["smtp_from_address"], outgoing))
        result = {"imap": "skip", "smtp": "skip"}

        async def test(kind, key, operation, options):
            self.checks.pop(key, None)
            data = await probe(operation, options)
            if data is False:
                result[kind] = "bad"
                result[kind+"Error"] = "Нет соединения. Проверьте сервер, порт и данные входа."
            else:
                self.remember(key, data or True)
                result[kind] = "ok"

        tasks = []
        if value.only != "smtp":
            tasks.append(test("imap", ikey, check_incoming, incoming))
        if outgoing and not value.receiveOnly:
            tasks.append(test("smtp", skey, check_outgoing, outgoing))
        await asyncio.gather(*tasks)
        return {**result, **self.checks.get(ikey, EMPTY)}

    async def helper(self, value, builtin):
        pair = value.connection(builtin)
        key = fingerprint(pair)
        self.checks.pop(key, None)
        if await probe(check_helper, *pair) is False:
            raise Problem("Hermes недоступен. Почтой можно пользоваться без него.")
        self.remember(key, True)
        return {"ok": True}


class Wizard:
    def __init__(self):
        self.builtin = (settings.hermes_api_url, settings.hermes_api_key.get_secret_value())
        self.owner = setup_owner.read_owner()
        self.lock = asyncio.Lock()
        self.sessions = {}
        self.attempts = deque(maxlen=12)

    async def load(self):
        if self.owner:
            setup_owner.apply_owner(self.owner)
            return
        if settings.imap_enabled or settings.app_auth_username != "pending" or settings.panel_totp_enabled:
            raise RuntimeError("Browser setup requires a clean installation")
        async with AsyncSessionLocal() as db:
            if (await db.scalar(select(Email.id).limit(1)) is not None or
                    await db.scalar(select(PanelSession.digest).limit(1)) is not None):
                raise RuntimeError("Refusing to set up an existing database")
        settings.mail_sync_on_start = False

    def mode(self, part):
        if not self.owner:
            return "first"
        if part == "hermes" and not (self.owner["helper"] and settings.hermes_api_url
                                     and settings.hermes_api_key.get_secret_value()):
            return "hermes"
        if not settings.imap_enabled:
            return "mail"
        if part == "smtp" and not settings.smtp_host:
            return "smtp"
        return "done" if settings.mail_sync_on_start else "sync"

    def status(self, request, mode):
        status = dict(mode=mode, freeGiB=free_space(), server=str(request.base_url).rstrip("/"),
                      hermesAvailable=all(self.builtin))
        if mode == "sync":
            status.update(self.owner["catalog"])
        if mode == "smtp":
            status.update(box=settings.smtp_from_address, imapHost=settings.imap_host, imapLogin=settings.imap_user,
                          imapPort=settings.imap_port, allowMove=settings.imap_move_enabled)
        return status

    def unlock(self, request, code):
        now = time.monotonic()
        if len(self.attempts) == self.attempts.maxlen and self.attempts[0] > now - 60:
            raise Problem("Слишком много попыток. Повторите через минуту.", "install", 429)
        self.attempts.append(now)
        issued = validate_code(code, int(time.time() * 1000))
        if not setup_owner.consume_code(issued):
            raise Problem("Код уже использован. Получите новый код на сервере.", "install")
        token = secrets.token_urlsafe(32)
        self.sessions.clear()
        self.sessions[fingerprint(token)] = Session()
        response = JSONResponse({"ok": True, **self.status(request, "first")})
        response.set_cookie(COOKIE, token, max_age=1800, secure=True, httponly=True, samesite="strict", path="/")
        return response

    def session(self, request, mode):
        now = time.monotonic()
        self.sessions = {key: session for key, session in self.sessions.items() if session.expires > now}
        if mode == "first":
            session = self.sessions.get(fingerprint(request.cookies.get(COOKIE, "")))
            if session is None:
                raise Problem("Время настройки истекло. Введите код установки заново.", status=410)
            return session
        key = panel_login.session_digest(request)
        if not key or not request.state.panel_cookie_authenticated:
            raise Problem("Войдите в панель.", status=401)
        if len(self.sessions) >= 16 and key not in self.sessions:
            self.sessions.pop(next(iter(self.sessions)))
        return self.sessions.setdefault(key, Session())

    async def finish(self, request, mode, session, value):
        first = mode == "first"
        if ((value.owner is not None) != first or
                (value.mail and mode not in {"first", "mail", "smtp"}) or
                (mode in {"mail", "smtp"} and not value.mail) or
                (value.sync and mode not in {"first", "mail", "sync"}) or
                (value.hermes and mode not in {"first", "hermes"}) or
                (mode == "hermes" and not value.hermes) or
                (mode == "sync" and not value.sync) or mode == "done"):
            raise Problem("Этот шаг настройки уже завершён или недоступен.", status=409)
        record = dict(self.owner or {"helper": False, "catalog": EMPTY})
        config = dict(record.get("config", {}))
        if first:
            value.owner.check()
            if value.owner.two and session.verified_step is None:
                raise Problem("Подтвердите второй фактор.", "code")
            record["name"] = value.owner.name.strip()
            config.update(app_auth_username=value.owner.email,
                          app_auth_password=await asyncio.to_thread(setup_owner.password_hash, value.owner.password),
                          app_totp_secret=session.seed if value.owner.two else "",
                          app_totp_required=value.owner.two, imap_enabled=False, imap_move_enabled=False,
                          mail_sync_on_start=False, smtp_host="", smtp_user="", smtp_password="",
                          hermes_api_url="", hermes_api_key="", hermes_background_learning_enabled=False)
        if value.mail:
            incoming, outgoing = value.mail.incoming(), value.mail.outgoing()
            catalog = session.checks.get(fingerprint(incoming))
            if not catalog or (not value.mail.receiveOnly and not session.checks.get(
                    fingerprint((value.mail.box, outgoing)))):
                raise Problem("Проверьте подключение с выбранными параметрами.", "box")
            if mode == "smtp":
                if value.mail.receiveOnly or any(incoming[k] != config[k] for k in incoming):
                    raise Problem("Для подключения отправки укажите прежние данные входа IMAP.", "app")
            else:
                config.update(imap_move_enabled=value.mail.allowMove)
                record["catalog"] = catalog
            for secret in {value.mail.app, outgoing["smtp_password"]} - {""}:
                if await asyncio.to_thread(setup_owner.matches, secret, config["app_auth_password"]):
                    raise Problem("Используйте разные пароли панели и почты.", "app")
            config.update(incoming, **outgoing, imap_enabled=True)
        policy = preferences = None
        if mode in {"first", "mail", "sync"} and config["imap_enabled"]:
            policy = ImportPolicy(folders=[], drafts=False)
            if value.sync:
                policy, preferences = value.sync.selection(record["catalog"], free_space())
                config["mail_sync_on_start"] = True
                record["catalog"] = EMPTY
        elif value.sync:
            raise Problem("Сначала подключите почту.")
        if value.hermes:
            pair = value.hermes.connection(self.builtin)
            if fingerprint(pair) not in session.checks:
                raise Problem("Проверьте доступность Hermes.", "assistant")
            record["helper"] = True
            config.update(hermes_background_learning_enabled=True)
            if value.hermes.assistant:
                config.update(hermes_api_url=pair[0], hermes_api_key=pair[1])
            else:
                # The bundled assistant's address and token stay in the operator's environment.
                config.pop("hermes_api_url", None)
                config.pop("hermes_api_key", None)
        record["config"] = config
        if first and value.owner.two:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await panel_totp.record_enrollment(db, session.seed, session.verified_step, int(time.time()))
            except SQLAlchemyError:
                raise Problem("Не удалось сохранить подтверждение входа. Повторите настройку.", status=503) from None
        old = settings.model_copy()
        try:
            if value.hermes and not value.hermes.assistant:
                settings.hermes_api_url = self.builtin[0]
                settings.hermes_api_key = SecretStr(self.builtin[1])
            setup_owner.apply_owner(record)
            if value.hermes:
                # The owner may already have edited this profile while Hermes was offline.
                profile = read_owner_work_profile(strict=True)
                bio = value.hermes.bio.strip()
                if bio and bio not in profile.get("preferences", []):
                    if len(profile.get("preferences", [])) >= 12:
                        raise Problem("В профиле уже 12 предпочтений. Освободите место или оставьте поле пустым.", "bio")
                    profile.setdefault("preferences", []).append(bio)
                profile.setdefault("name", record["name"])
                save_owner_work_profile(json.dumps(profile).encode())
                learning.setup_mode(value.hermes.scope)
            if policy is not None:
                save_import_policy(settings.mail_storage_path, policy)
            if preferences:
                save_sync(settings.mail_storage_path, preferences)
            setup_owner.store_owner(record, first)
        except Exception:
            for name in type(settings).model_fields:
                setattr(settings, name, getattr(old, name))
            raise
        self.owner = record
        self.sessions.clear()
        await request.app.state.start_mail_services()
        response = JSONResponse({"ok": True, "next": "/"})
        if first:
            try:
                async with AsyncSessionLocal.begin() as db:
                    grant = await panel_login.grant_session(db, request, "/", int(time.time()))
                response.headers.append("set-cookie", grant.headers["set-cookie"])
            except SQLAlchemyError:
                # The owner is already durable. Never replay setup to recover a browser session.
                response = JSONResponse({"ok": True, "next": "/login"})
            response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response


@router.get("/setup")
async def setup_page(request: Request):
    wizard = getattr(request.app.state, "wizard", None)
    if not wizard or wizard.mode(request.query_params.get("part")) == "done":
        return RedirectResponse("/", 303)
    return FileResponse("static/setup.html", media_type="text/html")


async def body(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise Problem("Ожидался JSON.", status=415)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024**2:
            raise Problem("Слишком большой запрос.", status=413)
        raw.extend(chunk)
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise Problem("Проверьте данные мастера.")
    return value


@router.get("/api/setup/status")
async def status(request: Request):
    wizard = getattr(request.app.state, "wizard", None)
    if not wizard or (wizard.owner and not request.state.panel_cookie_authenticated):
        return JSONResponse({"mode": "done"})
    if not wizard.owner:
        session = wizard.sessions.get(fingerprint(request.cookies.get(COOKIE, "")))
        if session and session.expires > time.monotonic():
            return {**wizard.status(request, "first"), "unlocked": True}
        return {"mode": "first", "server": str(request.base_url).rstrip("/")}
    return wizard.status(request, wizard.mode(request.query_params.get("part")))


@router.post("/api/setup/{action}")
async def handle(request: Request, action: str):
    wizard = getattr(request.app.state, "wizard", None)
    if not wizard or action not in ACTIONS:
        return JSONResponse({"detail": "Настройка недоступна."}, status_code=404)
    try:
        data = await body(request)
        async with wizard.lock:
            mode = wizard.mode(request.query_params.get("part"))
            if mode == "done" or (mode != "first" and not request.state.panel_cookie_authenticated):
                raise Problem("Войдите в панель.", status=401)
            code = data.get("code", "")
            if not isinstance(code, str):
                raise Problem("Проверьте код.")
            if action == "unlock" and mode == "first":
                return wizard.unlock(request, code)
            session = wizard.session(request, mode)
            if action in {"totp", "verify"} and mode == "first":
                return session.totp(code if action == "verify" else None)
            if action == "mail" and mode in {"first", "mail", "smtp"}:
                return await session.mail(MailProbe.model_validate(data))
            if action == "hermes" and mode in {"first", "hermes"}:
                return await session.helper(HelperProbe.model_validate(data), wizard.builtin)
            if action == "finish":
                return await wizard.finish(request, mode, session, Finish.model_validate(data))
            raise Problem("Шаг недоступен.", status=409)
    except Problem as exc:
        return JSONResponse(exc.payload, status_code=exc.status)
    except (ValueError, RecursionError):
        return JSONResponse({"detail": "Проверьте формат полей мастера."}, status_code=400)
    except OSError:
        return JSONResponse({"detail": "Не удалось записать настройки. Проверьте диск и права."}, status_code=503)
