from unittest.mock import AsyncMock, call

import pytest

from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder
from src.mail.thread_browse import load_thread


def body(header):
    return dict(uid=header.uid, message_id=header.message_id, identifiers=header.identifiers,
                subject=header.subject, sender=header.sender, sent_at=None, received_at=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("provide_source", [True, False])
async def test_same_uid_in_two_folders_uses_each_examine_epoch(provide_source):
    source = MailboxFolder("INBOX", "/", True)
    sent = MailboxFolder("Sent", "/", True)
    epochs = {source: 71, sent: 98}
    headers = {
        source: FolderHeader(4, "Order", "a@test", None, False, "<a>", ("<a>",)),
        sent: FolderHeader(4, "Re: Order", "b@test", None, False, "<b>", ("<a>", "<b>")),
    }
    client = AsyncMock()

    def examine(folder):
        client.selected = folder
        return epochs[folder], 1

    client.examine_folder.side_effect = examine
    client.browse_folder_messages.side_effect = lambda ids: [body(headers[client.selected])]
    client.find_thread_headers.side_effect = lambda anchors: ([headers[client.selected]], False)
    client.sender_headers.return_value = [], False
    source_epoch, _ = await client.examine_folder(source)
    kwargs = {"source_validity": source_epoch} if provide_source else {}
    messages, partial = await load_thread(client, source, [source, sent], {4}, **kwargs)

    assert not partial
    assert client.examine_folder.await_args_list == [call(source), call(sent)]
    assert {m["message_id"]: m["mailbox_locations"] for m in messages} == {
        "<a>": [{"folder": "INBOX", "uid_validity": 71, "uid": 4}] if provide_source else [],
        "<b>": [{"folder": "Sent", "uid_validity": 98, "uid": 4}],
    }


@pytest.mark.asyncio
async def test_movement_seed_and_discovered_message_keep_source_epoch():
    folder = MailboxFolder("INBOX/Перемещения", "/", True)
    headers = [FolderHeader(uid, "Груз 1234", "a@test", None, False, f"<{uid}>", (f"<{uid}>",))
               for uid in (4, 8)]
    client = AsyncMock()
    client.movement_headers.return_value = headers, False
    client.browse_folder_messages.side_effect = lambda ids: [body(h) for h in headers if h.uid in ids]
    messages, partial = await load_thread(client, folder, [folder], {4}, source_validity=45)

    assert not partial
    client.examine_folder.assert_not_awaited()
    assert [m["mailbox_locations"] for m in messages] == [
        [{"folder": folder.path, "uid_validity": 45, "uid": 8}],
        [{"folder": folder.path, "uid_validity": 45, "uid": 4}],
    ]
