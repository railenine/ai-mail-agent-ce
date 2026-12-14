import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.api import folder_read, workspace_read
from src.api.compose import require_owner_session
from src.db import ArchivedFolderMembership as Membership, Email, EmailMailbox
from src.main import app
from test_workspace_read import read_panel  # noqa: F401


URL = "/api/workspace/folder-read/"
SCOPE = {"path":"INBOX", "source":"archive"}


@pytest.mark.asyncio
async def test_batch_reads_one_archive_folder_and_excludes_late_delivery(read_panel, monkeypatch):
    client, sessions = read_panel
    assert (await client.post(URL+"preview", json=SCOPE)).status_code == 403
    monkeypatch.setitem(app.dependency_overrides, require_owner_session, lambda: None)
    async with sessions.begin() as db:
        db.add(Membership(email_id=1, folder="INBOX/Child", is_read=False))
    preview = (await client.post(URL+"preview", json=SCOPE)).json()
    assert preview["count"] == 3
    async with sessions.begin() as db:
        db.add(Email(id=4, message_id="late", sender="sender@example.test"))
        await db.flush()
        db.add(Membership(email_id=4, folder="INBOX", is_read=False))
    remote = AsyncMock(return_value={1})
    monkeypatch.setattr(folder_read, "confirm_remote", remote)
    confirmation = {**SCOPE, "token":preview["token"]}
    assert (await client.post(URL+"apply", json={**confirmation, "path":"INBOX/Child"})).status_code == 409
    assert (await client.post(URL+"apply", json=confirmation)).json() == {"count":3, "pending":1}
    remote.assert_awaited_once_with("INBOX", 9, {1, 2})
    assert (await client.post(URL+"apply", json=confirmation)).status_code == 409
    async with sessions() as db:
        assert not (await db.get(Membership, (1, "INBOX/Child"))).is_read
        assert not (await db.get(Membership, (4, "INBOX"))).is_read
        assert (await db.get(Membership, (3, "INBOX"))).is_read
        assert (await db.get(EmailMailbox, 1)).is_read
        assert not (await db.get(EmailMailbox, 2)).is_read
    assert (await client.post(URL+"preview", json=SCOPE)).json()["count"] == 1


@pytest.mark.asyncio
async def test_imap_batch_verifies_epoch_and_tracks_only_confirmed_uids(read_panel, monkeypatch):
    client, sessions = read_panel
    monkeypatch.setitem(app.dependency_overrides, require_owner_session, lambda: None)
    scope = {**SCOPE, "source":"imap"}
    finder = AsyncMock(side_effect=[(9,[1,2]), (11,[1,2]), (9,[1,2])])
    remote = AsyncMock(return_value={2})
    monkeypatch.setattr(folder_read, "imap_targets", finder)
    monkeypatch.setattr(folder_read, "confirm_remote", remote)
    plan = (await client.post(URL+"preview", json=scope)).json()
    assert plan["count"] == 2
    action = {**scope, "token":plan["token"]}
    assert (await client.post(URL+"apply", json=action)).status_code == 409
    remote.assert_not_awaited()
    assert (await client.post(URL+"apply", json=action)).json() == {"count":1, "pending":1}
    async with sessions() as db:
        assert list(await db.scalars(select(Membership.email_id).where(Membership.is_read))) == [2]
        assert list(await db.scalars(select(EmailMailbox.uid).where(EmailMailbox.is_read))) == [2]


@pytest.mark.asyncio
async def test_archive_commit_and_second_read_can_finish_while_imap_store_waits(read_panel, monkeypatch):
    client, sessions = read_panel
    entered, finish = asyncio.Event(), asyncio.Event()
    async def delayed(card):
        if card.uid == 1:
            entered.set()
            await finish.wait()
    monkeypatch.setattr(workspace_read, "live_seen", delayed)
    async def opened(mid):
        return await client.post("/api/workspace/message-read", json={"folder":"INBOX","archive_id":mid},
                                 headers={"Prefer":"respond-async"})
    first = asyncio.create_task(opened(1))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        async with sessions() as db:
            assert (await db.get(Membership, (1,"INBOX"))).is_read
            assert not (await db.get(EmailMailbox,1)).is_read
        second = await asyncio.wait_for(opened(2), 4)
        assert second.json()["imap"] == "syncing"
    finally:
        finish.set()
        await first
    async with sessions() as db:
        assert (await db.get(EmailMailbox,1)).is_read and (await db.get(EmailMailbox,2)).is_read
