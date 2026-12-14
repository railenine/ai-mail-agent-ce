import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.mail import thread_titles
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient
from src.mail.thread_titles import live_reader_subject


INBOX = MailboxFolder("INBOX", "/", True)
PROJECTS = MailboxFolder("Projects", "/", True)
ROOT_ID = "<root@example.test>"
NOW = datetime(2026, 11, 27, tzinfo=UTC)


def message(uid, *, subject=None, message_id=None, refs=(ROOT_ID,)):
    message_id = message_id or f"<reply-{uid}@example.test>"
    return {
        "uid": uid, "subject": subject or f"Reply {uid}", "sender": "test@example.test",
        "message_id": message_id, "identifiers": (*refs, message_id), "received_at": NOW,
    }


@pytest.mark.asyncio
async def test_full_detail_finds_other_folder_root_by_own_id_without_fetching_its_body():
    # Model a full reader loaded with recent replies; its normal reference
    # search has no room for the opener in another folder.
    messages = [message(uid) for uid in range(FOLDER_WINDOW, 0, -1)]
    snapshot = [dict(item) for item in messages]
    root_headers = b"Message-ID: <root@example.test>\r\nSubject: Original topic\r\n\r\n"
    client = IMAPClient("example.test", 993, "user", "password")
    client.examine_folder = AsyncMock(return_value=(11, 60))
    client.client = SimpleNamespace(
        uid_search=AsyncMock(side_effect=[
            SimpleNamespace(result="OK", lines=[b"", b"SEARCH complete"]),
            SimpleNamespace(result="OK", lines=[b"7", b"SEARCH complete"]),
        ]),
        uid=AsyncMock(return_value=SimpleNamespace(result="OK", lines=[
            f"1 FETCH (UID 7 BODY[HEADER.FIELDS (MESSAGE-ID SUBJECT)]<0> {{{len(root_headers)}}}".encode(),
            root_headers, b")", b"FETCH complete",
        ])),
    )

    assert await live_reader_subject(client, INBOX, [INBOX, PROJECTS], messages) == "Original topic"
    assert messages == snapshot
    assert [call.args for call in client.examine_folder.await_args_list] == [(INBOX,), (PROJECTS,)]
    assert [call.args for call in client.client.uid_search.await_args_list] == [
        (f'HEADER Message-ID "{ROOT_ID}"',), (f'HEADER Message-ID "{ROOT_ID}"',),
    ]
    command, uids, fields = client.client.uid.call_args.args
    assert (command, uids) == ("FETCH", "7")
    assert "BODY.PEEK[HEADER.FIELDS " in fields
    client.client.uid.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_root", [True, False])
async def test_no_lookup_with_loaded_root_or_without_ancestry(with_root):
    root = message(1, subject="Opening", message_id=ROOT_ID, refs=())
    messages = [message(2), root] if with_root else [root]
    client = SimpleNamespace(examine_folder=AsyncMock(), _candidate_headers=AsyncMock())
    assert await live_reader_subject(client, INBOX, [INBOX], messages) == "Opening"
    client.examine_folder.assert_not_called()
    client._candidate_headers.assert_not_called()


@pytest.mark.asyncio
async def test_wrong_own_id_or_intermediate_reply_cannot_supply_title():
    client = SimpleNamespace(
        examine_folder=AsyncMock(return_value=(1, 2)),
        _candidate_headers=AsyncMock(return_value=([
            FolderHeader(1, "Substring collision", "", NOW, False, "<other@example.test>", ()),
            FolderHeader(2, "Not a root", "", NOW, False, ROOT_ID, ("<earlier@example.test>", ROOT_ID)),
        ], False)),
    )
    assert await live_reader_subject(client, INBOX, [INBOX], [message(1)]) == "Reply 1"


@pytest.mark.asyncio
async def test_common_ancestor_in_another_cargo_scope_cannot_supply_title():
    source = MailboxFolder("INBOX/Перемещения", "/", True)
    client = SimpleNamespace(
        examine_folder=AsyncMock(return_value=(1, 1)),
        _candidate_headers=AsyncMock(return_value=([
            FolderHeader(1, "Груз 1234", "", NOW, False, ROOT_ID, (ROOT_ID,)),
        ], False)),
    )
    assert await live_reader_subject(client, source, [source], [message(2, subject="Грузы 123+456")]) == "Грузы 123+456"


@pytest.mark.asyncio
async def test_lookup_caps_folders_and_timeout_falls_back(monkeypatch):
    examine = AsyncMock(return_value=(1, 1))
    searches = AsyncMock(return_value=([], False))
    client = SimpleNamespace(examine_folder=examine, _candidate_headers=searches)
    folders = [MailboxFolder(f"Projects/{i:02}", "/", True) for i in range(30)]
    assert await live_reader_subject(client, INBOX, folders, [message(1)]) == "Reply 1"
    assert examine.await_count == searches.await_count == 8

    async def slow(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(thread_titles, "_ROOT_LOOKUP_SECONDS", 0.001)
    client.examine_folder = AsyncMock(side_effect=slow)
    assert await live_reader_subject(client, INBOX, folders, [message(1)]) == "Reply 1"
    client.examine_folder.assert_awaited_once_with(INBOX)
