"""Owner-only task board over the same archive/live flags as the reader."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import emails, flag_tasks, panel_login, workspace
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_engine, init_db
from src.db.archive_models import LiveMailMark
from src.db.models import Thread
from src.mail.archive_workspace import workspace_archive
from src.mail.folders import MailboxFolder
from src.mail import message_marks
from src.mail.message_marks import account_key
from test_folder_threading import panel  # noqa: F401


STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def live(uid, *, epoch=9, favorite=False, account=None):
    return LiveMailMark(account=account or account_key(), folder="INBOX", epoch=epoch, uid=uid,
                        is_favorite=favorite, follow_up="todo", subject="Order", sender="a@example.test",
                        unread=True, received_at=STAMP)


async def items(http):
    response = await http.get("flag-tasks")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    data = response.json()
    return [dict(row, thread_ids=data["thread_members"].get(row["thread_key"], row["thread_ids"]))
            for row in data["items"]]


async def active(http):
    response = await http.get("flag-tasks/count")
    assert response.status_code == 200
    return response.json()["active"]


@pytest.mark.asyncio
async def test_flag_clocks_survive_restart_and_concurrent_completion(tmp_path, monkeypatch):
    # Bulk actions use the same per-original mutations as individual cards.
    clock = iter(STAMP + timedelta(days=d) for d in range(10, 30))
    monkeypatch.setattr(message_marks, "datetime", SimpleNamespace(now=lambda tz: next(clock)))
    monkeypatch.setattr(settings, "imap_enabled", False)
    url = f"sqlite+aiosqlite:///{tmp_path / 'clock.db'}"
    engine = get_engine(url)

    async def board():
        async with sessions() as db:
            return (await flag_tasks.flag_tasks(db))["items"]

    try:
        await init_db(engine)
        sessions = async_sessionmaker(engine)
        async with sessions() as db:
            for i in range(1, 4):
                db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="s@example.test",
                             received_at=STAMP + timedelta(days=i)))
            await db.commit()
            for status, ids in (("todo", (2, 3, 1)), ("in_progress", (3, 1, 2))):
                for i in ids:
                    await emails.update_follow_up(i, emails.FollowUpUpdate(follow_up=status), db)
        first = await board()
        async with sessions() as db:
            await emails.update_follow_up(3, emails.FollowUpUpdate(follow_up="in_progress"), db)
        assert await board() == first
    finally:
        await engine.dispose()

    engine = get_engine(url)
    try:
        await init_db(engine)
        sessions = async_sessionmaker(engine)
        rows = await board()
        assert rows == first
        for field, expected in (("received_at", [1, 2, 3]), ("flagged_at", [2, 3, 1]),
                                ("changed_at", [3, 1, 2])):
            assert [r["archive_id"] for r in sorted(rows, key=lambda x: x[field])] == expected
            assert all(r[field].tzinfo == UTC for r in rows)
        target = rows[0]

        async def finish():
            async with sessions() as db:
                return await flag_tasks.complete_if_current(db, target, target["version"])

        assert sorted(await asyncio.gather(finish(), finish())) == [False, True]
        completed = (await board())[0]
        assert completed["follow_up"] == "done" and completed["version"] != target["version"]
        assert completed["flagged_at"] == target["flagged_at"] and completed["changed_at"] > target["changed_at"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_version_and_reassignment_with_identical_clocks(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(message_marks, "datetime", SimpleNamespace(now=lambda tz: STAMP))
    async with sessions() as db:
        db.add_all(Email(id=i, message_id=f"<{i}@example.test>", sender="s@example.test",
                         received_at=STAMP, follow_up="todo") for i in (1, 2))
        await db.commit()
    a, b = await items(http)
    assert a["version"] != b["version"] and a["flagged_at"] is a["changed_at"] is None
    assert await items(http) == [a, b]
    async with sessions() as db:
        assert await flag_tasks.complete_if_current(db, a, a["version"])
        assert not await flag_tasks.complete_if_current(db, a, a["version"])
    done, _ = await items(http)
    assert done["flagged_at"] is None and done["changed_at"] == STAMP.isoformat()
    url = f"https://localhost/api/emails/{b['archive_id']}/follow-up"
    old = b
    for _ in range(2):
        assert (await http.patch(url, json={"follow_up":None})).status_code == 200
        assert await items(http) == [done]
        assert (await http.patch(url, json={"follow_up":"todo"})).status_code == 200
        _, current = await items(http)
        assert current["flagged_at"] == current["changed_at"] == STAMP.isoformat()
        assert current["version"] != old["version"]
        async with sessions() as db:
            assert not await flag_tasks.complete_if_current(db, old, old["version"])
        old = current
    response = await http.post("https://localhost/api/emails/archive-trash", json={"email_ids":[b["archive_id"]]})
    assert response.status_code == 200
    async with sessions() as db:
        assert not await flag_tasks.complete_if_current(db, old, old["version"])


@pytest.mark.asyncio
async def test_flag_board_counts_originals_not_copies_or_conversations(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        for i, status in enumerate(("todo", "in_progress", None, "done", "todo"), 1):
            db.add(Email(
                id=i, message_id=f"<{i}@example.test>", subject=f"Subject {i}", sender=f"s{i}@example.test",
                imap_identifiers=["<1@example.test>"] if i in (2, 3) else [],
                raw_archive_path=f"{i}.eml", received_at=STAMP + timedelta(days=i), follow_up=status,
                archive_trashed_at=STAMP if i == 5 else None, is_favorite=i == 2,
                body_text="x" * 1000 + "not-in-task", body_html="<p>not-in-task</p>",
                attachments_metadata=[{"filename": "real.txt", "is_attachment": True}] if i == 1 else [],
            ))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="INBOX" if i == 1 else "Sent", is_read=i == 2))
        db.add(ArchivedFolderMembership(email_id=1, folder="Project"))
        db.add(EmailMailbox(email_id=1, folder="INBOX", uid_validity=9, uid=2, last_seen_at=STAMP))
        db.add_all([live(2), live(2, epoch=10), live(3, account="other")])
        await db.commit()
    with monkeypatch.context() as context:
        context.setattr(workspace_archive, "for_read", AsyncMock(side_effect=AssertionError("expensive badge query")))
        assert await active(http) == 3
    rows = await items(http)
    assert len(rows) == len({row["key"] for row in rows}) == 4
    archived = {r["archive_id"]: r for r in rows}
    assert set(archived) == {1, 2, 4, None}
    first, second = archived[1], archived[2]
    assert first["folders"] == ["INBOX", "Project"]
    assert first["live_keys"] == [{"folder":"INBOX", "uid_validity":9, "uid":2}]
    assert first["thread_key"] == second["thread_key"]
    assert set(first["thread_ids"]) == set(second["thread_ids"]) == {1, 2, 3}
    assert first["activity_at"] == "2026-01-04T00:00:00+00:00"
    assert first["unread"] and first["has_attachments"] and not first["is_favorite"]
    assert not second["unread"] and not second["has_attachments"] and second["is_favorite"]
    assert len(first["preview"]) == 240 and "not-in-task" not in repr(rows)
    assert archived[None]["uid_validity"] == 10 and archived[None]["thread_ids"] == []
    assert (await http.patch("https://localhost/api/emails/1/follow-up", json={"follow_up":"done"})).status_code == 200
    assert (await http.patch("https://localhost/api/emails/2/follow-up", json={"follow_up":None})).status_code == 200
    assert await active(http) == 1
    assert {(i["archive_id"], i["follow_up"]) for i in await items(http)} == {(1,"done"), (4,"done"), (None,"todo")}


@pytest.mark.asyncio
async def test_legacy_and_archive_only_tasks_with_imap_off(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(settings, "imap_enabled", False)
    async with sessions() as db:
        thread = Thread(subject="Thread")
        db.add(thread)
        await db.flush()
        for i in range(1, 3):
            db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="s@example.test",
                         thread_id=thread.id, received_at=STAMP, follow_up="todo"))
        db.add(live(1))
        await db.commit()
    assert await active(http) == 2
    rows = await items(http)
    assert [r["thread_ids"] for r in rows] == [[1,2], [1,2]]
    assert rows[0]["legacy_key"] == rows[1]["legacy_key"] == f"thread-{thread.id}"


@pytest.mark.asyncio
async def test_task_board_requires_owner_session_and_same_origin(panel, monkeypatch):
    http, _ = panel
    assert await items(http) == [] and await active(http) == 0
    assert (await http.patch("flag-tasks", json={}, headers={"Sec-Fetch-Site":"cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    auth = ("user", "synthetic")
    assert (await http.get("flag-tasks", auth=auth)).status_code == 403
    assert (await http.get("flag-tasks/count", auth=auth)).status_code == 403
    assert (await http.patch("flag-tasks", auth=auth, json={})).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("favorite", [False, True])
async def test_pending_flag_rechecks_folder_epoch_and_uid_without_mutating_imap(panel, monkeypatch, favorite):
    http, sessions = panel
    async with sessions() as db:
        db.add(live(31, favorite=favorite))
        await db.commit()
    row, = await items(http)
    payload = {key:row[key] for key in ("key", "folder", "uid_validity", "uid")}
    payload["follow_up"] = "in_progress"
    client = SimpleNamespace(
        reader_identity_intact=True,
        list_reader_folders=AsyncMock(return_value=(False, [MailboxFolder("INBOX", "/", True)])),
        examine_reader_folder=AsyncMock(return_value=(10, 1)),
        browse_folder_uid_headers=AsyncMock(return_value=[SimpleNamespace(uid=31)]),
    )

    @asynccontextmanager
    async def session():
        yield client

    monkeypatch.setattr(workspace, "imap_session", session)
    assert (await http.patch("flag-tasks", json=dict(payload, uid=7))).status_code == 409
    client.list_reader_folders.assert_not_called()
    assert (await http.patch("flag-tasks", json=payload)).status_code == 409
    client.browse_folder_uid_headers.assert_not_called()
    client.examine_reader_folder.return_value = (9, 1)
    client.browse_folder_uid_headers.return_value = []
    assert (await http.patch("flag-tasks", json=payload)).status_code == 409
    assert (await items(http))[0]["follow_up"] == "todo"
    client.browse_folder_uid_headers.return_value = [SimpleNamespace(uid=31)]
    response = await http.patch("flag-tasks", json=payload)
    assert response.json() == {"id":None, "follow_up":"in_progress", "is_favorite":favorite}
    updated, = await items(http)
    assert updated["follow_up"] == "in_progress" and updated["flagged_at"] is None
    assert updated["changed_at"].endswith("+00:00") and updated["version"] != row["version"]
    assert (await http.patch("flag-tasks", json=payload)).status_code == 200
    assert (await items(http))[0] == updated
    async with sessions() as db:
        assert not await flag_tasks.complete_if_current(db, row, row["version"])
        assert await flag_tasks.complete_if_current(db, updated, updated["version"])
        assert not await flag_tasks.complete_if_current(db, updated, updated["version"])
    assert (await items(http))[0]["follow_up"] == "done"
    assert (await http.patch("flag-tasks", json=dict(payload, follow_up=None))).status_code == 200
    assert (await http.patch("flag-tasks", json=payload)).status_code == 409
    assert await items(http) == []
    async with sessions() as db:
        record = await db.get(LiveMailMark, (account_key(), "INBOX", 9, 31))
        # Keep the removal until import, but exclude it from both the board and live marks.
        assert record.is_favorite is favorite and record.follow_up is None
        assert record.flagged_at is None and record.changed_at is not None
        assert len(record.flag_version) == 32 and record.flag_version != updated["version"]
        marks = await message_marks.load_marks(db, live=True)
        assert bool(marks.pending) is favorite and not marks.tasks


@pytest.mark.asyncio
async def test_stale_epoch_is_not_counted_and_promotion_invalidates_the_old_action(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        db.add(live(7))
        await db.commit()
    pending, = await items(http)
    with monkeypatch.context() as context:
        catalog = SimpleNamespace(coverage={"INBOX": SimpleNamespace(validity=123)})
        context.setattr(workspace_archive, "verified_catalog", lambda db: catalog)
        assert await items(http) == [] and await active(http) == 0
        catalog.coverage.clear()
        assert await items(http) == [] and await active(http) == 0
    async with sessions() as db:
        db.add(Email(id=2, message_id="<2@example.test>", sender="s@example.test",
                     raw_archive_path="2.eml", received_at=STAMP, follow_up="in_progress"))
        await db.flush()
        db.add(EmailMailbox(email_id=2, folder="INBOX", uid_validity=9, uid=7, last_seen_at=STAMP))
        await db.commit()
    payload = {key:pending[key] for key in ("key", "folder", "uid_validity", "uid")}
    payload["follow_up"] = "done"
    client = SimpleNamespace(
        reader_identity_intact=True,
        list_reader_folders=AsyncMock(return_value=(False, [MailboxFolder("INBOX", "/", True)])),
        examine_reader_folder=AsyncMock(return_value=(9, 1)),
        browse_folder_uid_headers=AsyncMock(return_value=[SimpleNamespace(uid=7)]),
    )

    @asynccontextmanager
    async def session():
        yield client

    monkeypatch.setattr(workspace, "imap_session", session)
    assert (await http.patch("flag-tasks", json=payload)).status_code == 409
    async with sessions() as db:
        assert not await flag_tasks.complete_if_current(db, pending, pending["version"])
    updated, = await items(http)
    assert updated["archive_id"] == 2 and updated["follow_up"] == "in_progress"
    assert await active(http) == 1


@pytest.mark.asyncio
async def test_same_size_overlapping_cargo_and_reference_threads_do_not_collapse(panel):
    http, sessions = panel
    async with sessions() as db:
        for i, subject in enumerate(["Груз 40", "Груз №40 прибыл", "Подтверждение"], 1):
            db.add(Email(
                id=i, message_id=f"<{i}@example.test>", subject=subject, sender=f"s{i}@example.test",
                imap_identifiers=["<1@example.test>"] if i == 3 else [],
                raw_archive_path=f"{i}.eml", received_at=STAMP + timedelta(days=i),
                follow_up="todo" if i > 1 else None,
            ))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="Перемещения" if i < 3 else "INBOX"))
        await db.commit()
    ordinary, cargo = await items(http)
    assert set(ordinary["thread_ids"]) == {1, 3} and set(cargo["thread_ids"]) == {1, 2}
    assert ordinary["thread_key"] != cargo["thread_key"]
    for row in (ordinary, cargo):
        response = await http.get("flag-tasks/thread", params={"email_id": row["archive_id"]})
        assert response.status_code == 200
        assert {m["archive_id"] for m in response.json()["messages"]} == set(row["thread_ids"])


@pytest.mark.asyncio
async def test_many_flags_share_one_membership_across_batches(panel):
    http, sessions = panel
    count = 301
    async with sessions() as db:
        db.add_all(Email(id=i, message_id=f"<{i}@test>", sender="author@example.test", subject="Order",
                         received_at=STAMP, raw_archive_path=f"{i}.eml", follow_up="in_progress")
                   for i in range(1, count + 1))
        await db.flush()
        db.add_all(ArchivedFolderMembership(email_id=i, folder="INBOX") for i in range(1, count + 1))
        await db.commit()
    response = (await http.get("flag-tasks")).json()
    assert await active(http) == len(response["items"]) == count
    shared, = response["thread_members"].values()
    assert sorted(shared) == list(range(1, count + 1))
    assert all(r["thread_ids"] == [] and r["thread_key"] in response["thread_members"] for r in response["items"])
