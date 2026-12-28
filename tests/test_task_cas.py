"""Offline task edits against disposable archive copies and independent writers."""

import asyncio
import os
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import emails, flag_tasks, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email, get_db, get_engine, init_db
from src.mail import message_marks
from src.mail.archive_workspace import load_index, workspace_archive
from src.mail.events import mail_events
from src.mail.folders import MailboxFolder
from src.main import app
from test_folder_threading import panel as local_panel  # noqa: F401


STAMP = datetime(2026, 1, 1, tzinfo=UTC)
LEGACY = "https://localhost/api/emails/3/follow-up"
CAS = LEGACY + "/conditional"
CONFLICT = {"detail": {"code": "stale_follow_up"}}


@asynccontextmanager
async def isolated_engine(tmp_path):
    """Only opt in to a local, explicitly named test DB. Isolate each case."""
    if "CE13_TEST_PG" not in os.environ:
        engine = get_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}")
        try:
            yield engine
        finally:
            await engine.dispose()
        return
    url = make_url(os.environ["CE13_TEST_PG"].strip())
    if (url.drivername != "postgresql+asyncpg" or url.host != "127.0.0.1"
            or url.query or url.database != "ce13_test"):
        pytest.fail("Only a dedicated local ce13_test PostgreSQL database is supported")
    schema = "task_cas_" + uuid4().hex
    admin = create_async_engine(url, hide_parameters=True)
    engine = create_async_engine(url, hide_parameters=True, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with admin.begin() as conn:
            await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        try:
            async with engine.connect() as conn:
                assert (await conn.exec_driver_sql("SELECT current_schema()")).scalar_one() == schema
            yield engine
        finally:
            await engine.dispose()
            async with admin.begin() as conn:
                await conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await admin.dispose()


@pytest_asyncio.fixture
async def panel(local_panel, tmp_path, monkeypatch):
    http, _ = local_panel
    async with isolated_engine(tmp_path) as engine:
        await init_db(engine)
        sessions = async_sessionmaker(engine)

        async def session():
            async with sessions() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, session)
        yield http, sessions


async def seed(sessions, status="todo"):
    async with sessions() as db:
        db.add(Email(id=3, message_id="<3@example.test>", sender="s@example.test", subject="Order",
                     received_at=STAMP, raw_archive_path="3.eml", follow_up=status))
        await db.flush()
        db.add_all(ArchivedFolderMembership(email_id=3, folder=name) for name in ("INBOX", "Filed"))
        await db.commit()


async def read(http, path="INBOX"):
    response = await http.get("archive/thread", params={"path": path, "email_id": 3, "order": "newest"})
    assert response.status_code == 200
    row, = response.json()["messages"]
    assert row["archive_id"] == 3 and re.fullmatch("[0-9a-f]{32}", row["follow_up_version"])
    return row["follow_up"], row["follow_up_version"]


async def stored(sessions):
    async with sessions() as db:
        return (await db.execute(select(
            Email.follow_up, Email.flag_version, Email.flagged_at, Email.changed_at,
        ).where(Email.id == 3))).one()


async def write(http, version, status, expected_code=200):
    response = await http.patch(CAS, json={"follow_up": status, "expected_version": version})
    assert response.status_code == expected_code, response.text
    if expected_code == 409:
        assert response.json() == CONFLICT
    if expected_code == 200:
        token = response.json()["follow_up_version"]
        assert re.fullmatch("[0-9a-f]{32}", token)
        assert response.json() == {"id": 3, "follow_up": status, "follow_up_version": token}
        return token


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["todo", None])
async def test_stable_legacy_version_and_aba_even_after_rebuild(panel, monkeypatch, initial):
    http, sessions = panel
    await seed(sessions, initial)
    monkeypatch.setattr(message_marks, "datetime", SimpleNamespace(now=lambda tz: STAMP))
    expected = sha256(f"legacy-flag:archive-3:{initial}".encode()).hexdigest()[:32]
    assert await read(http) == (initial, expected)
    workspace_archive.invalidate()
    assert await read(http, "Filed") == (initial, expected)
    assert await stored(sessions) == (initial, None, None, None)
    items = (await http.get("flag-tasks")).json()["items"]
    assert [r["version"] for r in items] == ([expected] if initial else [])

    folders = [MailboxFolder(path, "/", True) for path in ("INBOX", "Filed")]

    async def rebuild(prior=None):
        async with sessions() as db:
            return await load_index(db, folders, None, {}, settings.mail_storage_path, b"fixed", prior=prior)

    before = await rebuild()
    events = Mock()
    monkeypatch.setattr(mail_events, "changed", events)
    generation = workspace_archive.generation
    assert await write(http, expected, initial) == expected
    assert await stored(sessions) == (initial, None, None, None)
    events.assert_not_called()
    assert workspace_archive.generation == generation
    middle = "done" if initial else "todo"
    first = await write(http, expected, middle)
    assert first != expected and await read(http, "Filed") == (middle, first)
    active, = (await http.get("flag-tasks")).json()["items"]
    assert active["version"] == first
    # A missing response does not authorize another write, even to the same status.
    await write(http, expected, middle, 409)
    latest = await write(http, first, initial)
    assert len({expected, first, latest}) == 3
    await write(http, expected, "in_progress", 409)
    assert await read(http) == (initial, latest)
    assert events.call_count == 2 and workspace_archive.generation == generation + 2
    assert (await stored(sessions)).flagged_at is None
    for after in (await rebuild(), await rebuild(before)):
        for folder in folders:
            assert before.revision(folder, 3) != after.revision(folder, 3)


@pytest.mark.asyncio
async def test_noop_preserves_dates_and_unrelated_marks_do_not_advance_version(panel):
    http, sessions = panel
    await seed(sessions, None)
    _, initial = await read(http)
    token = await write(http, initial, "todo")
    marked = await stored(sessions)
    assert marked.flagged_at and marked.flagged_at == marked.changed_at
    for field in ("favorite", "important"):
        result = await http.patch(LEGACY.replace("follow-up", field), json={"is_" + field: True})
        assert result.status_code == 200
    assert await write(http, token, "todo") == token
    assert await stored(sessions) == marked
    second = await write(http, token, "in_progress")
    current = await stored(sessions)
    assert current.flagged_at == marked.flagged_at and current.changed_at >= marked.changed_at
    cleared = await write(http, second, None)
    current = await stored(sessions)
    assert current.flagged_at is None and current.changed_at and current.flag_version == cleared


@pytest.mark.asyncio
async def test_panel_and_hermes_updates_invalidate_offline_edits_and_vice_versa(panel):
    http, sessions = panel
    await seed(sessions)
    task, = (await http.get("flag-tasks")).json()["items"]
    assert await read(http) == ("todo", task["version"])
    result = await http.patch(LEGACY, json={"follow_up": "in_progress"})
    assert result.json() == {"id": 3, "follow_up": "in_progress"}
    await write(http, task["version"], "done", 409)
    current, = (await http.get("flag-tasks")).json()["items"]
    assert await read(http) == ("in_progress", current["version"])
    async with sessions() as db:
        assert await flag_tasks.complete_if_current(db, current, current["version"])
    await write(http, current["version"], None, 409)
    status, done = await read(http)
    assert status == "done"
    await write(http, done, "in_progress")
    async with sessions() as db:
        assert not await flag_tasks.complete_if_current(db, current, current["version"])
    assert (await stored(sessions)).follow_up == "in_progress"


@pytest.mark.asyncio
async def test_invalid_or_unauthorized_requests_cannot_change_flags(panel, monkeypatch):
    http, sessions = panel
    await seed(sessions)
    _, token = await read(http)
    valid = {"follow_up": None, "expected_version": token}
    for payload in [
        {"expected_version": token}, {"follow_up": None}, dict(valid, other=True),
        dict(valid, follow_up="unknown"), dict(valid, follow_up=False),
        *(dict(valid, expected_version=v) for v in [None, 42, "", "A"*32, "x"*32, token[:-1], token+"f", token+"\n"]),
    ]:
        assert (await http.patch(CAS, json=payload)).status_code == 422
    assert (await http.patch(CAS, json=valid, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.patch(CAS, json=valid)).status_code == 401
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    assert (await http.patch(CAS, json=valid)).status_code == 403
    assert await stored(sessions) == ("todo", None, None, None)


@pytest.mark.asyncio
async def test_missing_and_trashed_are_unavailable_even_with_a_valid_version(panel):
    http, sessions = panel
    await write(http, "a"*32, "done", 404)
    await seed(sessions)
    _, token = await read(http)
    result = await http.post("https://localhost/api/emails/archive-trash", json={"email_ids": [3]})
    assert result.status_code == 200
    await write(http, token, "done", 404)
    assert await stored(sessions) == ("todo", None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", [False, True])
async def test_import_of_pre_versioned_uid_cannot_restore_an_old_archive_token(panel, clear):
    http, sessions = panel
    await seed(sessions, "todo" if clear else None)
    _, token = await read(http)
    pending = SimpleNamespace(follow_up=None if clear else "todo", flagged_at=None if clear else STAMP,
                              changed_at=STAMP + timedelta(days=1), flag_version=None)
    async with sessions() as db:
        await message_marks.promote_flag(db, 3, pending)
        await db.commit()
    assert (await stored(sessions)).flag_version
    await write(http, token, "done", 409)
    assert (await read(http))[0] == pending.follow_up


@pytest.mark.asyncio
@pytest.mark.parametrize("interleaving", ["trash", "aba", "after_commit"])
async def test_visible_version_and_own_commit_survive_interleaved_writes(panel, monkeypatch, interleaving):
    http, sessions = panel
    await seed(sessions, None)
    _, initial = await read(http)
    current = await write(http, initial, "todo")
    commits = []

    class RacingSession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            if getattr(statement, "is_update", False):
                async with sessions() as other:
                    if interleaving == "trash":
                        await emails.set_archive_trash(other, [3], trash=True)
                    if interleaving == "aba":
                        for value in ("done", "todo"):
                            await emails.update_follow_up(3, emails.FollowUpUpdate(follow_up=value), other)
            return await super().execute(statement, *args, **kwargs)

        async def commit(self):
            await super().commit()
            commits.append(await stored(sessions))
            if interleaving == "after_commit":
                async with sessions() as other:
                    await emails.update_follow_up(3, emails.FollowUpUpdate(follow_up="done"), other)

    async def session():
        async with RacingSession(sessions.kw["bind"]) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    if interleaving == "after_commit":
        own = await write(http, current, "in_progress")
        assert len(commits) == 1 and commits[0][:2] == ("in_progress", own)
        final = await stored(sessions)
        assert final.follow_up == "done" and final.flag_version != own
    else:
        await write(http, current, "in_progress", 404 if interleaving == "trash" else 409)
        assert not commits
        final = await stored(sessions)
        assert final.follow_up == "todo"
        assert (final.flag_version == current) == (interleaving == "trash")


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [None, "todo"])
async def test_two_writers_reach_update_with_same_token(panel, monkeypatch, initial):
    http, sessions = panel
    await seed(sessions, initial)
    barrier = asyncio.Barrier(2)

    class ConcurrentSession(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            if getattr(statement, "is_update", False):
                # Both requests have already read and validated the old version.
                await asyncio.wait_for(barrier.wait(), timeout=10)
            return await super().execute(statement, *args, **kwargs)

    async def session():
        async with ConcurrentSession(sessions.kw["bind"]) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    _, version = await read(http)
    events = Mock()
    monkeypatch.setattr(mail_events, "changed", events)
    results = await asyncio.gather(*(http.patch(CAS, json={"follow_up": status, "expected_version": version})
                                     for status in ("in_progress", "done")))
    winner, loser = sorted(results, key=lambda r: r.status_code)
    assert (winner.status_code, loser.status_code) == (200, 409)
    assert loser.json() == CONFLICT
    outcome = winner.json()
    assert outcome["follow_up_version"] != version
    assert (await stored(sessions))[:2] == (outcome["follow_up"], outcome["follow_up_version"])
    events.assert_called_once_with()
