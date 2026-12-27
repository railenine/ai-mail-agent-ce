"""Private, owner-only settings for the single mailbox served by this panel."""
import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import Input, require_owner_session
from src.api.mail_search import Search
from src.api.workspace import MoveRoute
from src.config import settings
from src.db import Email, get_db
from src.mail import hermes_learning as learning
from src.mail import hermes_memory
from src.mail.archive import archive_status
from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import (
    OwnerWorkProfile, read_owner_work_profile, read_private, save_owner_work_profile, write_private,
)
from src.mail.sync_preferences import SyncPreferences, read_sync, save_sync


async def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/settings", route_class=MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])
Revision = Annotated[str, Field(min_length=1, max_length=64)]
_settings_lock = asyncio.Lock()


class ProfileUpdate(OwnerWorkProfile):
    revision: Revision


class SyncUpdate(SyncPreferences):
    revision: Revision


class SavedQuery(Search):
    scope: Literal["folder", "archive", "imap", "personal"]

    @model_validator(mode="after")
    def reusable(self):
        if self.model_fields_set & {"limit", "cursor"} or len(self.q) > 200:
            raise ValueError("Only search criteria can be saved")
        if self.path and any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            raise ValueError("Invalid folder")
        return self


class SavedSearch(Input):
    id: str = Field(pattern=r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    name: str = Field(min_length=1, max_length=100)
    params: SavedQuery

    @model_validator(mode="after")
    def clean_name(self):
        if not self.name.strip() or any(ord(c) < 32 or ord(c) == 127 for c in self.name):
            raise ValueError("Invalid search name")
        self.name = self.name.strip()
        return self


class SavedSearches(Input):
    items: list[SavedSearch] = Field(max_length=1024)

    @model_validator(mode="after")
    def unique(self):
        if (len({item.id for item in self.items}) != len(self.items)
                or len({item.name.casefold() for item in self.items}) != len(self.items)):
            raise ValueError("Duplicate search")
        return self

    def serialized(self):
        return self.model_dump_json(exclude_none=True, exclude={
            "revision": True, "items": {"__all__": {"params": {"cursor", "limit"}}}
        }).encode()


class SearchesUpdate(SavedSearches):
    revision: Revision


def _searches(update):
    # Store criteria only. Bind even the revision of an empty list to this mailbox.
    key = owner_key()
    path = Path(settings.mail_storage_path) / f".saved-searches-{key}.json"
    max_bytes = 1024 * 1024

    def response(value):
        raw = value.serialized()
        return dict(json.loads(raw), revision=hashlib.sha256(key.encode() + raw).hexdigest())

    try:
        raw = read_private(path, max_bytes=max_bytes)
        if len(raw) > max_bytes:
            raise ValueError("Invalid saved search file")
        current = SavedSearches.model_validate_json(raw)
    except FileNotFoundError:
        current = SavedSearches(items=[])
    original = response(current)
    if update is None:
        return original
    if update.revision != original["revision"]:
        raise HTTPException(409, "Запросы изменились в другом окне.")
    raw = update.serialized()
    if len(raw) > max_bytes:
        raise HTTPException(422, "Список запросов слишком большой.")
    write_private(path, raw)
    return response(update)


@router.get("/saved-searches")
async def get_searches():
    return await _settings("searches")


@router.put("/saved-searches")
async def set_searches(value: SearchesUpdate):
    return await _settings("searches", value)


def _exchange(kind, update):
    if kind == "searches":
        return _searches(update)
    root = settings.mail_storage_path
    if kind == "profile":
        model = OwnerWorkProfile
        value = model(**read_owner_work_profile(strict=True))
    else:
        model = SyncPreferences
        value = read_sync(root)

    def revision(item):
        return hashlib.sha256((owner_key() + kind + item.model_dump_json()).encode()).hexdigest()

    if update is not None:
        if update.revision != revision(value):
            raise HTTPException(409, "Настройки изменились в другом окне.")
        changes = update.model_dump(exclude={"revision"}, exclude_unset=True)
        value = model(**(value.model_dump() | changes))
        if kind == "profile":
            save_owner_work_profile(value.model_dump_json().encode())
        else:
            save_sync(root, value)
    return dict(value.model_dump(), revision=revision(value))


async def _settings(kind, update=None):
    async with _settings_lock:
        try:
            return await asyncio.to_thread(_exchange, kind, update)
        except (OSError, ValueError):
            raise HTTPException(503, "Настройки недоступны.") from None


@router.get("/profile")
async def get_profile():
    return await _settings("profile")


@router.put("/profile")
async def set_profile(value: ProfileUpdate):
    return await _settings("profile", value)


async def _memory(operation, *args):
    try:
        return await asyncio.to_thread(operation, *args)
    except hermes_memory.Conflict:
        raise HTTPException(409, "Память изменилась. Обновите список.") from None
    except hermes_memory.InvalidChange:
        raise HTTPException(422, "Такая запись уже есть или достигнут лимит записей.") from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Рабочая память недоступна.") from None


@router.get("/memory")
async def get_memory():
    return await _memory(hermes_memory.read)


@router.put("/memory")
async def change_memory(value: hermes_memory.Change):
    return await _memory(hermes_memory.update, value)


class LearningUpdate(Input):
    revision: Revision
    mode: Literal["off", "new", "archive", "all"]


async def _learning(operation, *args):
    try:
        mode = await asyncio.to_thread(operation, *args)
    except learning.StaleMode:
        raise HTTPException(409, "Режим изменился в другом окне.") from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Режим анализа недоступен.") from None
    result = dict(revision=str(mode.revision), mode=mode.scope,
                  since=mode.since, enabled=learning.enabled())
    if learning.browser_setup():
        result.update(modes=learning.SCOPES, available=result["enabled"],
                      enabled=result["enabled"] and mode.scope != "off")
    return result


@router.get("/learning")
async def get_learning():
    return await _learning(learning.read_mode)


@router.put("/learning")
async def set_learning(value: LearningUpdate, db: AsyncSession = Depends(get_db)):
    async with learning.dispatch_lock:
        if not learning.browser_setup() and value.mode not in ("new", "all"):
            raise HTTPException(422, "Режим анализа не поддерживается.")
        maximum = await db.scalar(select(func.max(Email.id))) or 0
        if learning.browser_setup():
            return await _learning(learning.set_consent, value.revision, value.mode, maximum)
        return await _learning(learning.change_mode, value.revision, value.mode == "new", maximum)


def _status(request, data):
    monitor = getattr(request.app.state, "mail_monitor", None)
    checks = getattr(request.app.state, "sync_checks", None)
    return dict(data, connected=bool(monitor and monitor.imap.is_connected),
                state=archive_status["state"] if settings.mail_sync_on_start and settings.imap_enabled else "disabled",
                last_scan_at=archive_status["last_scan_at"], last_success_at=checks.last_success_at if checks else None)


@router.get("/sync")
async def get_sync(request: Request):
    return _status(request, await _settings("sync"))


@router.post("/sync/check", responses={202: {"description": "Archive check queued or running"}})
async def request_sync_check(request: Request, response: Response):
    result = request.app.state.sync_checks.request()
    if result["state"] in {"queued", "running"}:
        response.status_code = 202
    return result


@router.get("/sync/check/{check_id}")
async def get_sync_check(request: Request, check_id: str):
    result = request.app.state.sync_checks.get(check_id)
    if result is None:
        raise HTTPException(404, detail={"code": "sync_check_not_found"})
    return result


@router.put("/sync")
async def set_sync(request: Request, value: SyncUpdate):
    result = await _settings("sync", value)
    for event in ("archive_wakeup", "sync_settings_changed"):
        wakeup = getattr(request.app.state, event, None)
        if wakeup is not None:
            wakeup.set()
    return _status(request, result)
