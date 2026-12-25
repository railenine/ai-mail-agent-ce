import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.api import unread_from, workspace, workspace_read
from src.api.compose import require_owner_session
from src.api.workspace_reader import LiveCard, issue_read_selector
from src.config import settings
from src.db import ArchivedFolderMembership as Membership, Email, EmailMailbox
from src.mail.archive_workspace import workspace_archive
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient
from src.mail.imap_move import IMAPMoveError
from src.mail.preview_signature import unpack, sign
from src.main import app
from test_workspace_read import FOLDER, read_panel  # noqa: F401

URL = "/api/workspace/unread-from/"
SCOPE = {"folder_path": "INBOX", "thread_anchor": 3, "archive_id": 2}
READ = "/api/workspace/message-read"


@pytest.fixture
def imap(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_owner_session, lambda: None)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(workspace_read, "live_seen", AsyncMock())

    async def store(folder, epoch, uids, confirmed, *, seen):
        assert folder == FOLDER and epoch == 9 and seen is False
        confirmed.update(uids)

    client = SimpleNamespace(list_reader_folders=AsyncMock(return_value=(None, [FOLDER])),
                             mark_folder_uids_seen=AsyncMock(side_effect=store))

    @asynccontextmanager
    async def session(*, timeout_seconds):
        assert timeout_seconds <= 30
        yield client

    monkeypatch.setattr(workspace, "imap_session", session)
    return client.mark_folder_uids_seen


async def plan(client, scope=SCOPE):
    preview = await client.post(URL + "preview", json=scope)
    preview.raise_for_status()
    return {**scope, "token": preview.json()["token"]}


@pytest.mark.asyncio
async def test_owner_only_and_strict_input(read_panel, monkeypatch):
    client, _ = read_panel
    assert (await client.post(URL + "preview", json=SCOPE)).status_code == 403
    assert (await client.post(URL + "apply", json={**SCOPE, "token": "test"})).status_code == 403
    monkeypatch.setitem(app.dependency_overrides, require_owner_session, lambda: None)
    for invalid in [{"archive_id": True}, {"folder_path": "INBOX", "archive_id": 2},
                    {**SCOPE, "read_bindings": ["test"]}, {**SCOPE, "agent_folder_id": 1},
                    {"read_bindings": []}, {"uid": 1}, {"single": True, **SCOPE},
                    {"single": True, "archive_id": 2}, {"single": True, "read_bindings": ["a", "b"]}]:
        assert (await client.post(URL + "preview", json=invalid)).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["archive", "imap", "detached"])
async def test_exact_row_unread_does_not_expand_to_newer_mail(read_panel, imap, kind):
    client, sessions = read_panel
    for mid in range(1, 4):
        (await client.post(READ, json={"archive_id": mid, "folder": "INBOX"})).raise_for_status()
    mid = 3 if kind == "detached" else 2
    async with sessions.begin() as db:
        db.add(Membership(email_id=mid, folder="Another", is_read=True))
    scope = {"single": True, "folder_path": "INBOX", "archive_id": mid}
    if kind == "imap":
        scope = {"single": True, "read_bindings": [issue_read_selector(LiveCard(FOLDER, 9, mid, False))]}
    action = await plan(client, scope)
    # Changing the requested scope after preview must never widen it to a range.
    bad = await client.post(URL + "apply", json={**SCOPE, "token": action["token"]})
    assert bad.status_code == 409
    imap.assert_not_awaited()
    result = await client.post(URL + "apply", json=action)
    assert result.json()["archive_copies"] == [{"archive_id": mid, "folder": "INBOX"}]
    assert result.json()["count"] == 1
    if kind != "detached":
        assert imap.await_count == 1 and imap.await_args.args[2] == {mid}
    else:
        imap.assert_not_awaited()
    async with sessions() as db:
        for i in range(1, 4):
            assert (await db.get(Membership, (i, "INBOX"))).is_read == (i != mid)
        assert (await db.get(Membership, (mid, "Another"))).is_read
    assert workspace_archive.snapshot.index.unread["INBOX"] == 1


@pytest.mark.asyncio
async def test_exact_row_rejects_missing_folder_after_move(read_panel, imap):
    client, _ = read_panel
    response = await client.post(URL + "preview", json={"single": True, "folder_path": "Missing", "archive_id": 2})
    assert response.status_code == 409
    imap.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_range_preserves_older_mail_and_folders(read_panel, imap):
    client, sessions = read_panel
    for mid in range(1, 4):
        (await client.post(READ, json={"archive_id": mid, "folder": "INBOX"})).raise_for_status()
    async with sessions.begin() as db:
        db.add(Membership(email_id=2, folder="Another", is_read=True))
    action = await plan(client)
    assert (await client.post(URL + "apply", json={**action, "archive_id": 1})).status_code == 409
    imap.assert_not_awaited()
    result = await client.post(URL + "apply", json=action)
    assert result.json() == {"count": 2, "imap_failed": 0, "archive_ids": [2, 3],
                             "archive_copies": [{"archive_id": i, "folder": "INBOX"} for i in (2, 3)],
                             "locations": [{"folder": "INBOX", "uid_validity": 9, "uid": 2}]}
    assert imap.await_args.args[2] == {2}
    async with sessions() as db:
        assert (await db.get(EmailMailbox, 1)).is_read
        assert not (await db.get(EmailMailbox, 2)).is_read
        assert (await db.get(Membership, (2, "Another"))).is_read
        assert not (await db.get(Membership, (3, "INBOX"))).is_read
        assert not (await db.get(Email, 3)).is_read
    assert workspace_archive.snapshot.index.unread["INBOX"] == 2
    assert workspace_archive.snapshot.index.title_headers[2].unread


@pytest.mark.asyncio
async def test_stale_epoch_no_store_and_no_local_changes(read_panel, imap):
    client, sessions = read_panel
    action = await plan(client)
    async with sessions.begin() as db:
        (await db.get(EmailMailbox, 2)).uid_validity = 10
    assert (await client.post(URL + "apply", json=action)).status_code == 409
    imap.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_failure_only_changes_detached_archive_copy(read_panel, imap):
    client, sessions = read_panel
    for mid in (2, 3):
        (await client.post(READ, json={"folder": "INBOX", "archive_id": mid})).raise_for_status()
    imap.side_effect = IMAPMoveError("imap_unavailable")
    result = await client.post(URL + "apply", json=await plan(client))
    assert result.json() == {"count": 1, "imap_failed": 1, "archive_ids": [3], "locations": [],
                             "archive_copies": [{"archive_id": 3, "folder": "INBOX"}]}
    async with sessions() as db:
        assert (await db.get(Membership, (2, "INBOX"))).is_read
        assert (await db.get(EmailMailbox, 2)).is_read
        assert not (await db.get(Membership, (3, "INBOX"))).is_read


@pytest.mark.asyncio
async def test_signed_live_targets_and_duplicates(read_panel, imap):
    client, _ = read_panel
    binding = issue_read_selector(LiveCard(FOLDER, 9, 2, False))
    for invalid in [[binding, binding], [binding + "bad"]]:
        assert (await client.post(URL + "preview", json={"read_bindings": invalid})).status_code == 409
    action = await plan(client, {"read_bindings": [binding, issue_read_selector(LiveCard(FOLDER, 9, 4, False))]})
    result = await client.post(URL + "apply", json=action)
    assert result.json()["archive_ids"] == [2]
    assert result.json()["count"] == 2
    assert imap.await_args.args[2] == {2, 4}


@pytest.mark.asyncio
async def test_unread_waits_for_earlier_deferred_read(read_panel, imap, monkeypatch):
    client, sessions = read_panel
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(card):
        entered.set()
        await finish.wait()

    monkeypatch.setattr(workspace_read, "live_seen", delayed)
    first = asyncio.create_task(client.post(READ, json={"folder": "INBOX", "archive_id": 2},
                                           headers={"Prefer": "respond-async"}))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        second = asyncio.create_task(client.post(URL + "apply", json=await plan(client)))
        await asyncio.sleep(.05)
        imap.assert_not_awaited()
    finally:
        finish.set()
        await first
    assert (await asyncio.wait_for(second, 4)).json()["count"] == 2
    async with sessions() as db:
        assert not (await db.get(EmailMailbox, 2)).is_read
        assert not (await db.get(Membership, (2, "INBOX"))).is_read


@pytest.mark.asyncio
async def test_remove_seen_revalidates_both_before_and_after_store():
    def ok(*lines):
        return SimpleNamespace(result="OK", lines=[*lines, b"OK"])

    async def wait(call):
        return await call

    protocol = SimpleNamespace(select=AsyncMock(return_value=ok(b"OK [UIDVALIDITY 9] Valid")),
                               uid=AsyncMock(return_value=ok()),
                               uid_search=AsyncMock(side_effect=[ok(b"1"), ok(b"1 2"), ok(b"1 2")]))
    wrapper = SimpleNamespace(client=protocol, mailbox_epoch_revision=0, _while_connected=wait)
    confirmed = set()
    with pytest.raises(IMAPMoveError):
        await IMAPClient.mark_folder_uids_seen(wrapper, FOLDER, 9, {1, 2}, confirmed, seen=False)
    protocol.uid.assert_not_awaited()
    await IMAPClient.mark_folder_uids_seen(wrapper, FOLDER, 9, {1, 2}, confirmed, seen=False)
    protocol.uid.assert_awaited_once_with("STORE", "1,2", "-FLAGS.SILENT", r"(\Seen)")
    assert protocol.uid_search.await_args.args == ("UID", "1,2", "UNSEEN")
    assert confirmed == {1, 2}


@pytest.mark.asyncio
async def test_direct_link_uses_original_date_and_rejects_changed_plan(read_panel, imap):
    client, _ = read_panel
    # UID 1 was ingested first but is newer than the two other messages.
    index = workspace_archive.snapshot.index
    index.sent_dates[1] = datetime(2099, 1, 1, tzinfo=timezone.utc)
    scope = {"archive_id": 3}
    preview = (await client.post(URL + "preview", json=scope)).json()
    assert preview["count"] == 2
    action = {**scope, "token": preview["token"]}
    index.sent_dates.pop(1)
    assert (await client.post(URL + "apply", json=action)).status_code == 409
    imap.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_link_not_reported_as_detached_and_expired_preview_rejected(read_panel, imap):
    client, sessions = read_panel
    async with sessions.begin() as db:
        (await db.get(Membership, (3, "INBOX"))).last_live_epoch = 9
    action = await plan(client)
    claims = unpack(unread_from.PURPOSE, action["token"])
    expired = sign(unread_from.PURPOSE, {**claims, "expires": 0})
    assert (await client.post(URL + "apply", json={**action, "token": expired})).status_code == 409
    imap.assert_not_awaited()
    result = await client.post(URL + "apply", json=action)
    assert result.json()["imap_failed"] == 1
    assert result.json()["archive_ids"] == [2]


@pytest.mark.asyncio
async def test_partial_warning_and_read_change_require_fresh_confirmation(read_panel, imap, monkeypatch):
    client, _ = read_panel
    # Keep a visibly limited branch scoped to the current rule. Neither a
    # change in completeness nor a later read may reuse that preview.
    members = AsyncMock(return_value=([1, 2, 3], True))
    monkeypatch.setattr(unread_from, "member_ids", members)
    preview = (await client.post(URL + "preview", json=SCOPE)).json()
    assert preview["partial"] and preview["count"] == 2
    action = {**SCOPE, "token": preview["token"]}
    members.return_value = ([1, 2, 3], False)
    assert (await client.post(URL + "apply", json=action)).status_code == 409
    members.return_value = ([1, 2, 3], True)
    (await client.post(READ, json={"folder": "INBOX", "archive_id": 3})).raise_for_status()
    assert (await client.post(URL + "apply", json=action)).status_code == 409
    imap.assert_not_awaited()


@pytest.mark.asyncio
async def test_signed_live_targets_continue_after_stale_folder(read_panel, imap):
    client, _ = read_panel
    missing = MailboxFolder("Gone", "/", True, wire_name=b"Gone")
    scope = {"read_bindings": [issue_read_selector(LiveCard(folder, 9, 2, False)) for folder in (missing, FOLDER)]}
    result = await client.post(URL + "apply", json=await plan(client, scope))
    assert result.json() == {"count": 1, "archive_ids": [2], "imap_failed": 1,
                             "archive_copies": [{"archive_id": 2, "folder": "INBOX"}],
                             "locations": [{"folder": "INBOX", "uid_validity": 9, "uid": 2}]}
    imap.assert_awaited_once()
