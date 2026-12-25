"""Owner-only task board over the same archive/live flags as the reader."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.api import panel_login, workspace
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.db.archive_models import LiveMailMark
from src.db.models import Thread
from src.mail.archive_workspace import workspace_archive
from src.mail.folders import MailboxFolder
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
    assert (await items(http))[0]["follow_up"] == "in_progress"
    assert (await http.patch("flag-tasks", json=dict(payload, follow_up=None))).status_code == 200
    assert (await http.patch("flag-tasks", json=payload)).status_code == 409
    assert await items(http) == []
    async with sessions() as db:
        record = await db.get(LiveMailMark, (account_key(), "INBOX", 9, 31))
        assert (record is not None) is favorite
        if record:
            assert record.is_favorite and record.follow_up is None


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
