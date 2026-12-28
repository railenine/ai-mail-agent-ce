"""Independent importance marks on archive copies and not-yet-imported IMAP UIDs."""
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.api.mail_search import Search
from src.api.workspace_reader import LiveCard, issue_read_selector
from src.db import ArchivedFolderMembership, Base, Email, EmailMailbox, init_db, get_engine
from src.db.archive_models import LiveMailMark
from src.db.models import Thread
from src.mail.archive_workspace import workspace_archive
from src.mail.folders import MailboxFolder
from src.mail.imap_search import live_page
from src.mail.message_marks import account_key, change_flag, task_version
from test_archive_first_workspace import panel as archive_panel  # noqa: F401
from test_workspace_marks import marked_panel  # noqa: F401
from test_workspace_search import SearchSession


def pending(uid, epoch=15):
    return LiveMailMark(account=account_key(), folder="INBOX", epoch=epoch, uid=uid, is_important=True,
                        subject="Order", sender="a@example.test", received_at=datetime.now(UTC), unread=True)


@pytest.mark.asyncio
async def test_filter_before_pagination_count_letters_and_keep_other_marks(marked_panel):
    sessions, options = marked_panel
    async with sessions() as db:
        for i in range(1, 54):
            db.add(Email(id=i, message_id=f"<test-{i}@test>", sender="test@example.org", subject=f"Order {i}",
                         raw_archive_path=f"{i}.eml", is_favorite=i == 1, follow_up="done" if i == 1 else None))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="INBOX"))
        await db.commit()
    async with httpx.AsyncClient(**options) as http:
        for i in (1, 2):
            assert (await http.patch(f"/api/emails/{i}/important", json={"is_important":True})).status_code == 200
        assert (await http.patch("/api/emails/1/important", json={"is_important":None})).status_code == 422
        assert (await http.patch("/api/emails/1/important", json={"is_important":False,"is_favorite":False})).status_code == 422
    async with httpx.AsyncClient(**options) as http:
        ws = "/api/workspace/"
        folder = ws+"folders/threads"
        params = dict(path="INBOX", archive_first=True)
        assert (await http.get(folder, params=params)).json()["has_more"]
        page = (await http.get(folder, params={**params, "important_only":True})).json()
        assert page["total"] == 2 and {r["archive_id"] for r in page["threads"]} == {1, 2}
        assert all(r["important_count"] == 1 for r in page["threads"])
        assert (await http.get(ws+"important/count")).json() == {"important_count":2}
        assert (await http.get(ws+"important/count?live_only=true")).json() == {"important_count":0}
        page = (await http.get(ws+"important?limit=1")).json()
        assert page["important_count"] == 2 and len(page["threads"]) == 1 and page["has_more"]
        search = (await http.post(ws+"search", json=dict(scope="archive", filter="important", q="Order"))).json()
        assert {r["archive_id"] for r in search["results"] if r["is_important"]} == {1, 2}
        assert (await http.patch("/api/emails/1/important", json={"is_important":False})).status_code == 200
        first = (await http.get("/api/emails/1")).json()
        assert first["is_favorite"] and first["follow_up"] == "done" and not first["is_important"]
        assert (await http.post("/api/emails/archive-trash", json={"email_ids":[2]})).status_code == 200
        assert (await http.get(ws+"important/count")).json() == {"important_count":0}
        assert (await http.post("/api/emails/archive-restore", json={"email_ids":[2]})).status_code == 200
        assert (await http.get(ws+"important/count")).json() == {"important_count":1}


@pytest.mark.parametrize("mode", ["archive", "imap", "legacy"])
@pytest.mark.asyncio
async def test_important_lists_letters_even_when_their_thread_has_a_newer_unmarked_reply(marked_panel, mode):
    sessions, options = marked_panel
    async with sessions() as db:
        thread = Thread(subject="Same subject")
        db.add(thread)
        await db.flush()
        for i in (1, 2, 3):
            db.add(Email(id=i, thread_id=thread.id, message_id=f"<same-{i}@test>",
                         imap_identifiers=["<same-1@test>", f"<same-{i}@test>"],
                         subject="Same subject", sender=f"sender-{i}@example.test",
                         received_at=datetime(2026, 1, i, tzinfo=UTC), is_important=i != 3,
                         is_favorite=i == 1, is_read=i == 2,
                         raw_archive_path=None if mode == "legacy" else f"{i}.eml"))
            await db.flush()
            if mode != "legacy":
                db.add(ArchivedFolderMembership(email_id=i, folder="INBOX", is_read=i == 2))
                db.add(EmailMailbox(email_id=i, folder="INBOX", uid_validity=10, uid=i + 10,
                                    is_read=i == 2, last_seen_at=datetime.now(UTC)))
        await db.commit()
    async with httpx.AsyncClient(**options) as http:
        async def listed(**params):
            response = await http.get("/api/workspace/important", params={"live_only": mode == "imap", **params})
            response.raise_for_status()
            return response.json()

        page = await listed(limit=1)
        assert page["total"] == page["important_count"] == 2 and page["has_more"]
        second = await listed(limit=1, offset=1)
        assert not second["has_more"]
        rows = page["threads"] + second["threads"]
        assert [r["anchor_id"] for r in rows] == [2, 1]
        assert [r["sender"] for r in rows] == ["sender-2@example.test", "sender-1@example.test"]
        assert [r["favorite_count"] for r in rows] == [0, 1]
        assert all(r["message_count"] == r["important_count"] == 1 for r in rows)
        if mode == "imap":
            assert [r["uid"] for r in rows] == [12, 11]
        if mode == "archive":
            filtered = await http.get("/api/workspace/folders/threads", params={
                "path": "INBOX", "archive_first": True, "important_only": True,
            })
            grouped, = filtered.json()["threads"]
            assert grouped["important_count"] == 2 and grouped["message_count"] == 3
        if mode == "legacy":
            assert all(r["legacy_key"] == f"thread-{thread.id}" for r in rows)
        assert [r["anchor_id"] for r in (await listed(unread=True))["threads"]] == [1]
        assert (await listed(q="sender-3"))["threads"] == []
        assert (await http.patch("/api/emails/2/important", json={"is_important": False})).is_success
        assert [r["anchor_id"] for r in (await listed())["threads"]] == [1]


@pytest.mark.asyncio
async def test_server_only_click_then_linked_uid_and_search(marked_panel, monkeypatch):
    sessions, options = marked_panel
    folder = MailboxFolder("INBOX", "/", True, b"INBOX")
    binding = issue_read_selector(LiveCard(folder, 88, 5, False))
    client = SearchSession()
    client.browse_folder_uid_headers = AsyncMock(return_value=[
        SimpleNamespace(uid=5, received_at=None, sender="a@example.test", subject="Order", unread=True)])

    @asynccontextmanager
    async def session():
        yield client

    monkeypatch.setattr(workspace, "imap_session", session)
    async with httpx.AsyncClient(**options) as http:
        url = "/api/workspace/message-marks"
        for change in ({"is_important":True}, {"is_favorite":True}, {"is_favorite":False}, {"follow_up":None}):
            result = await http.patch(url, json=dict(read_binding=binding, **change))
            assert result.status_code == 200 and result.json()["is_important"]
        flagged = []
        for _ in range(2):
            assert (await http.patch(url, json=dict(read_binding=binding, follow_up="todo"))).status_code == 200
            row, = (await http.get("/api/workspace/flag-tasks")).json()["items"]
            assert row["archive_id"] is None and row["flagged_at"] == row["changed_at"]
            assert row["flagged_at"].endswith("+00:00")
            flagged.append(row)
        assert flagged[0] == flagged[1]
        assert (await http.patch(url, json=dict(read_binding=binding, follow_up=None))).status_code == 200
        assert (await http.get("/api/workspace/important/count")).json()["important_count"] == 0
        assert (await http.get("/api/workspace/important?live_only=true")).json()["important_count"] == 1
        with monkeypatch.context() as context:
            catalog = SimpleNamespace(coverage={"INBOX": SimpleNamespace(validity=123)})
            context.setattr(workspace_archive, "verified_catalog", lambda db: catalog)
            context.setattr(workspace_archive, "for_read", AsyncMock(return_value=None))
            old = (await http.get("/api/workspace/important?live_only=true")).json()
            assert old["important_count"] == 0 and not old["threads"]
        async with sessions() as db:
            db.add(Email(id=1, message_id="linked", sender="a", is_important=True, is_favorite=True))
            await db.flush()
            db.add(EmailMailbox(email_id=1, folder="INBOX", uid_validity=88, uid=6, last_seen_at=datetime.now(UTC)))
            db.add(pending(6, epoch=88))  # A stale duplicate must never outrank the imported record.
            await db.commit()
            hits, _, _ = await live_page(db, client, Search(scope="folder", source="imap", collection="important", q="Order"), None)
            assert [(r["uid"], r["archive_id"], r["is_important"], r["is_favorite"]) for r in hits] == [
                (6, 1, True, True), (5, None, True, False)]
        linked = issue_read_selector(LiveCard(folder, 88, 6, False))
        client.browse_folder_uid_headers.return_value = [SimpleNamespace(uid=6)]
        result = await http.patch(url, json=dict(read_binding=linked, is_important=False))
        assert result.json()["id"] == 1 and not result.json()["is_important"] and result.json()["is_favorite"]
        async with sessions() as db:
            previous = task_version(await db.get(Email, 1))
        assert (await http.patch(url, json=dict(read_binding=linked, follow_up="todo"))).status_code == 200
        stale = await http.patch("/api/emails/1/follow-up/conditional",
                                 json={"follow_up": "done", "expected_version": previous})
        assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_follow_up"
        row, = (await http.get("/api/workspace/flag-tasks")).json()["items"]
        assert row["archive_id"] == 1 and row["flagged_at"] and row["flagged_at"] == row["changed_at"]
        current = (await http.get("/api/workspace/important?live_only=true")).json()
        assert current["important_count"] == 1 and [r["uid"] for r in current["threads"]] == [5]
        client.examine_reader_folder.return_value = (89, 2)
        assert (await http.patch(url, json=dict(read_binding=binding, is_important=False))).status_code == 409


@pytest.mark.asyncio
async def test_import_only_promotes_exact_epoch_and_uid(archive_panel):
    mail, sync, _, _, _, engine = archive_panel
    sessions = async_sessionmaker(engine)
    mail.add("INBOX", 3, "old", 1)
    mail.add("INBOX", 4, "current", 2)
    current = pending(4)
    change_flag(current, "todo")
    current.flagged_at = datetime(2026, 1, 3, tzinfo=UTC)
    change_flag(current, "in_progress")
    current.changed_at = datetime(2026, 1, 4, tzinfo=UTC)
    expected = (current.follow_up, current.flagged_at, current.changed_at, current.flag_version)
    async with sessions() as db:
        db.add_all([pending(3, epoch=14), current])
        await db.commit()
    await sync()
    # The server moved this exact original into another folder.
    header, wire = mail.messages["INBOX"].pop(4)
    mail.messages["Filed"][8] = replace(header, uid=8), wire
    await sync()
    async with sessions() as db:
        assert (await db.scalars(select(Email.message_id).where(Email.is_important.is_(True)))).all() == [
            "<current@example.test>"]
        row = (await db.scalars(select(Email).where(Email.follow_up.is_not(None)))).one()
        assert (row.follow_up, row.flagged_at.replace(tzinfo=UTC),
                row.changed_at.replace(tzinfo=UTC), row.flag_version) == expected
        assert await db.scalar(select(EmailMailbox.email_id).where(EmailMailbox.folder == "Filed")) == row.id
        assert not (await db.scalars(select(LiveMailMark))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared_in_archive, clear_offset, expected", [
    (True, 1, None), (False, 1, None),  # The latest action was to clear the flag.
    (True, 0, None), (False, 0, None),  # A tie must not resurrect a removed flag.
    (True, -1, "todo"), (False, -1, "todo"),  # Later, the owner explicitly set it again.
])
async def test_import_of_another_copy_preserves_latest_decision(archive_panel, cleared_in_archive, clear_offset, expected):
    mail, sync, _, _, _, engine = archive_panel
    sessions = async_sessionmaker(engine)
    mail.add("INBOX", 4, "shared", 1)
    await sync()
    header, wire = mail.messages["INBOX"][4]
    mail.messages["Filed"][8] = replace(header, uid=8), wire
    async with sessions() as db:
        original = (await db.scalars(select(Email))).one()
        copy = pending(8)
        copy.folder = "Filed"
        copy.is_important = False
        db.add(copy)
        removed, active = (original, copy) if cleared_in_archive else (copy, original)
        for row in (active, removed):
            change_flag(row, "todo")
            row.flagged_at = row.changed_at = datetime(2026, 1, 5, tzinfo=UTC)
        change_flag(removed, None)
        removed.changed_at = datetime(2026, 1, 5 + clear_offset, tzinfo=UTC)
        winner = active if expected else removed
        stamp, version = winner.changed_at, winner.flag_version
        await db.commit()
    await sync()
    async with sessions() as db:
        original = (await db.scalars(select(Email))).one()
        assert original.follow_up == expected and original.flag_version == version
        assert original.changed_at.replace(tzinfo=UTC) == stamp
        assert (original.flagged_at is None) is (expected is None)
        assert not await db.scalar(select(LiveMailMark))


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.asyncio
async def test_old_schema_upgrade_preserves_flags_and_does_not_restore_retired_labels(local):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/b560a3cd12ff_important_messages.py"
    spec = spec_from_file_location("important", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    def run(conn, direction):
        migration.op = Operations(MigrationContext.configure(conn))
        getattr(migration, direction)()

    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        # Before is_important was added SQLite did not yet have sync triggers.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine)() as db:
            db.add(Email(message_id="a", sender="a", follow_up="todo", is_favorite=True, importance="high"))
            db.add(pending(1))
            await db.commit()
        async with engine.begin() as conn:
            await conn.run_sync(run, "downgrade")
            if not local:
                await conn.run_sync(run, "upgrade")
        if local:
            await init_db(engine)
            await init_db(engine)
        async with async_sessionmaker(engine)() as db:
            row = await db.scalar(select(Email))
            assert not row.is_important and row.is_favorite and row.follow_up == "todo"
            assert not (await db.scalar(select(LiveMailMark))).is_important
    finally:
        await engine.dispose()
