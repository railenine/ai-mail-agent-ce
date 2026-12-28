"""Owner-only release discovery. Only the host helper can change a running image."""
import asyncio
import json
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, field_validator

from src import __version__
from src.api import update_catalog, update_plan
from src.api.compose import Input, require_owner_session
from src.api.workspace import MoveRoute
from src.config import settings
from src.mail.owner_work_profile import read_private, write_private


router = APIRouter(prefix="/updates", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
_check_lock = asyncio.Lock()
TERMINAL = {"completed", "failed", "recovered"}
DAY = 86400
DEFAULTS = dict(channel="stable", background=False, notify=True, available=None,
                checked_at=None, error=None, deferred_until=None)


class Preferences(Input):
    channel: Literal["stable", "rc"]
    background: bool
    notify: bool


class AvailableRelease(Input):
    version: str
    notes: str = Field(max_length=2000)
    published_at: str

    @field_validator("published_at")
    @classmethod
    def published_date(cls, value):
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        return value


class StoredPreferences(Preferences):
    installed: str
    available: AvailableRelease | None
    checked_at: str | None
    deferred_until: str | None
    error: str | None

    @field_validator("checked_at", "deferred_until")
    @classmethod
    def timestamp(cls, value):
        if value is not None and datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("Missing timezone")
        return value


class Selection(Input):
    version: str = Field(min_length=5, max_length=64)


class Confirmation(Selection):
    confirm: bool
    migration: bool = False


def _path(name):
    root = Path(settings.mail_storage_path) / ".updates"
    if root.is_symlink():
        raise HTTPException(503, "Каталог обновлений недоступен.")
    return root / (name + ".json")


def _read(name):
    try:
        raw = read_private(_path(name), max_bytes=65536)
        value = json.loads(raw)
        if not isinstance(value, dict) or len(raw) > 65536:
            raise ValueError
        return value
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError, OSError):
        raise HTTPException(503, "Не удалось прочитать состояние обновлений.") from None


def _write(name, value):
    try:
        write_private(_path(name), json.dumps(value, ensure_ascii=False).encode())
    except OSError:
        raise HTTPException(503, "Не удалось сохранить состояние обновлений.") from None


def _prefs():
    stored = _read("preferences")
    if not stored:
        return dict(DEFAULTS, installed=__version__)
    try:
        # A nonempty string such as "false" must never opt in to network activity.
        prefs = StoredPreferences.model_validate(DEFAULTS | stored)
        update_catalog.order(prefs.installed)
        if prefs.available is not None:
            update_catalog.order(prefs.available.version)
    except ValueError:
        raise HTTPException(503, "Не удалось прочитать настройки обновлений.") from None
    data = prefs.model_dump()
    if data.get("installed") != __version__:
        data.update(installed=__version__, available=None, checked_at=None, error=None, deferred_until=None)
    return data


def _age(stamp):
    try:
        return time.time() - datetime.fromisoformat(stamp).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return float("inf")


def _online(state):
    return (state.get("current") == __version__ and 0 <= _age(state.get("heartbeat")) < 50
            and re.fullmatch("[0-9a-f]{32}", str(state.get("lease"))) is not None)


def _migration_capable(state):
    return (state.get("migration_supported") is True
            and (update_plan.expected(__version__) != update_plan.SYNC
                 or state.get("sync_migration_supported") is True))


def _view():
    prefs, state, pending = _prefs(), _read("status"), _read("request")
    online = _online(state)
    job = state.get("job")
    if (pending and pending.get("id") != state.get("accepted")
            and pending.get("current") == __version__ and (not job or job["phase"] in TERMINAL)):
        disconnected = pending.get("lease") != state.get("lease")
        expired = _age(pending.get("updated_at")) >= 120 or disconnected
        job = dict(action=pending["action"], version=pending["version"], updated_at=pending["updated_at"],
                   phase="failed" if expired else "queued",
                   message=("Компонент перезапустился. Подтвердите действие снова." if disconnected
                            else "Срок запроса истёк. Повторите действие." if expired
                            else "Ожидаем подтверждения от сервера…"))
    rollback = state.get("rollback") if state.get("current") == __version__ else None
    return dict(current=__version__, **{key: prefs[key] for key in DEFAULTS},
                worker=online, job=job, history=state.get("history", []),
                rollback=rollback, migration_supported=online and _migration_capable(state),
                install_migration=update_plan.migration(__version__, (prefs["available"] or {}).get("version")),
                rollback_migration=update_plan.migration(__version__, rollback))


@router.get("")
async def status():
    # Opening the panel or settings never calls GitHub.
    return _view()


@router.post("/preferences")
async def preferences(values: Preferences):
    data = _prefs()
    if data["channel"] != values.channel:
        data.update(available=None, error=None, checked_at=None, deferred_until=None)
    data.update(values.model_dump())
    _write("preferences", data)
    return _view()


async def _check(automatic=False):
    if _check_lock.locked():
        if automatic:
            return
        raise HTTPException(409, "Проверка уже выполняется.")
    async with _check_lock:
        before = _prefs()
        if automatic and (not before["background"] or _age(before["checked_at"]) < DAY):
            return
        channel = before["channel"]
        error = None
        try:
            available = await asyncio.to_thread(update_catalog.discover, __version__, channel)
        except update_catalog.CatalogError as exc:
            available, error = None, str(exc)
        data = _prefs()
        if data["channel"] == channel and (not automatic or data["background"]):
            if (data["available"] or {}).get("version") != (available or {}).get("version"):
                data["deferred_until"] = None
            data.update(available=available, checked_at=datetime.now(UTC).isoformat(), error=error)
            _write("preferences", data)


@router.post("/check")
async def check():
    await _check()
    return _view()


@router.post("/defer")
async def defer(target: Selection):
    data = _prefs()
    if (data["available"] or {}).get("version") != target.version:
        raise HTTPException(409, "Список версий изменился.")
    data["deferred_until"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    _write("preferences", data)
    return _view()


def _queue(target, action):
    current = _view()
    if not target.confirm:
        raise HTTPException(422, "Подтвердите действие.")
    if not current["worker"]:
        raise HTTPException(409, "Компонент обновления недоступен.")
    if current["job"] and current["job"]["phase"] not in TERMINAL:
        raise HTTPException(409, "Дождитесь окончания текущей операции.")
    if action == "install":
        if ((current["available"] or {}).get("version") != target.version
                or not 0 <= _age(current["checked_at"]) < DAY
                or update_catalog.order(target.version) <= update_catalog.order(__version__)):
            raise HTTPException(409, "Снова проверьте доступные версии.")
    elif target.version != current["rollback"]:
        raise HTTPException(409, "Эта версия недоступна для отката.")
    if update_plan.skips_revision(__version__, target.version):
        raise HTTPException(409, "Сначала установите выпуск 0.11–0.13 с его компонентом обновления.")
    plan = current[action + "_migration"]
    if plan and not current["migration_supported"]:
        raise HTTPException(409, "Для изменения базы нужен новый компонент обновления.")
    if target.migration != bool(plan):
        raise HTTPException(409, "Повторно проверьте версию и подтвердите изменение структуры базы.")
    state = _read("status")
    if (not _online(state) or (plan and not _migration_capable(state))
            or (action == "rollback" and state.get("rollback") != target.version)):
        raise HTTPException(409, "Проверьте подключение компонента обновления.")
    _write("request", dict(action=action, current=__version__, version=target.version,
                           channel=current["channel"], lease=state["lease"], id=uuid.uuid4().hex,
                           updated_at=datetime.now(UTC).isoformat(), **({"migration": True} if plan else {})))
    return _view()


@router.post("/install")
async def install(target: Confirmation):
    return _queue(target, "install")


@router.post("/rollback")
async def rollback(target: Confirmation):
    return _queue(target, "rollback")


async def background_checks():
    while True:
        try:
            await _check(automatic=True)
        except HTTPException:
            # A missing or unreadable preferences file never enables outgoing checks.
            pass
        await asyncio.sleep(300)
