from contextlib import asynccontextmanager
from datetime import timedelta
from email import policy
from uuid import uuid4
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.mail import compose_service as service
from src.mail import draft_imap as imap
from src.mail import draft_worker as worker
from src.mail.folders import MailboxFolder
from test_compose_api import panel  # noqa: F401
from test_draft_attachments import upload
from src.mail.imap_move import IMAPMoveError

MID = "<draft-" + "a"*32 + "@mail-agent.invalid>"
FOLDER = MailboxFolder("Drafts", "/", True, kind="drafts")


@pytest.mark.asyncio
async def test_mirror_no_recipient_and_private_bcc(monkeypatch):
    monkeypatch.setattr(service.settings, "smtp_from_address", "me@example.test")
    draft = SimpleNamespace(mode="new", source={}, to=[], cc=[], bcc=[], subject="", body="Текст",
                            body_html="<div>Текст</div>", attachment_ids=[])
    raw = await service.prepare_draft_copy(None, draft, MID)
    assert BytesParser(policy=policy.default).parsebytes(raw).get_body(("plain",)).get_content().strip() == "Текст"
    with pytest.raises(service.ComposeError):
        await service.prepare_outgoing(None, draft, MID)
    draft.bcc = ["private@example.test"]
    assert b"private@example.test" in await service.prepare_draft_copy(None, draft, MID)
    delivered, recipients = await service.prepare_outgoing(None, draft, MID)
    assert b"private@example.test" not in delivered and recipients == draft.bcc


def test_only_dedicated_folder():
    other = MailboxFolder("Sub/Drafts", "/", True, kind="drafts")
    with pytest.raises(imap.MirrorUnavailable):
        imap.draft_folder([FOLDER, other])
    with pytest.raises(imap.MirrorUnavailable):
        imap.draft_folder([MailboxFolder("Inbox", "/", True)])
    special = MailboxFolder("Personal", "/", True, flags=frozenset({rb"\drafts"}), kind="drafts")
    assert imap.draft_folder([FOLDER, special]) == special


class Client:
    reader_identity_intact = True
    mailbox_epoch_revision = 0

    def __init__(self):
        self.data = {2: "<someone-else@example.test>"}
        self.client = self
        self.commands = []
        self.timeout = False

    async def _while_connected(self, command):
        return await command

    async def uid_search(self, *args, charset=None):
        if args[0] == "HEADER":
            hits = [str(uid) for uid, mid in self.data.items() if args[-1].strip('"') in mid]
        else:
            hits = [args[1]] if int(args[1]) in self.data else []
        return SimpleNamespace(result="OK", lines=[" ".join(hits).encode(), b"search done"])

    async def select(self, path):
        return SimpleNamespace(result="OK", lines=[b"OK [UIDVALIDITY 33] UIDs valid", b"[READ-WRITE] OK"])

    async def browse_folder_uid_headers(self, uids):
        return [SimpleNamespace(uid=uid, message_id=self.data[uid]) for uid in uids]

    async def append(self, raw, *, mailbox, flags):
        assert mailbox == '"Drafts"' and flags == r"(\Draft \Seen)"
        self.data[9] = MID
        self.commands.append("APPEND")
        if self.timeout:
            raise TimeoutError
        return SimpleNamespace(result="OK", lines=[])

    async def uid(self, command, uid, *rest):
        assert uid == "9"
        self.commands.append((command, uid))
        if command == "EXPUNGE":
            del self.data[int(uid)]
        return SimpleNamespace(result="OK", lines=[])


@pytest.mark.asyncio
async def test_uncertain_append_then_exact_retirement():
    client = Client()
    client.timeout = True
    with pytest.raises(TimeoutError):
        await imap.ensure_copy(client, FOLDER, MID, b"mail")
    assert await imap.ensure_copy(client, FOLDER, MID, b"mail") == 9
    assert client.commands == ["APPEND"]
    receipt = SimpleNamespace(folder="Drafts", epoch=33, uid=9, message_id=MID)
    for field, value in (("uid", 2), ("epoch", 34), ("folder", "Trash")):
        bad = SimpleNamespace(**{**vars(receipt), field:value})
        with pytest.raises(imap.MirrorUnavailable):
            await imap.retire_copy(client, FOLDER, 33, bad)
    assert client.commands == ["APPEND"]
    client.data[10] = MID
    with pytest.raises(IMAPMoveError):
        await imap.retire_copy(client, FOLDER, 33, receipt)
    del client.data[10]
    await imap.retire_copy(client, FOLDER, 33, receipt)
    await imap.retire_copy(client, FOLDER, 33, receipt)
    assert client.commands == ["APPEND", ("STORE", "9"), ("EXPUNGE", "9")]
    assert client.data == {2: "<someone-else@example.test>"}


@pytest.mark.asyncio
async def test_worker_updates_and_discards_only_its_own_copies(panel, monkeypatch, tmp_path):
    class Drafts(Client):
        def __init__(self):
            super().__init__()
            self.raw = []
            self.client.protocol = SimpleNamespace(capabilities={"UIDPLUS"})

        async def list_reader_folders(self, **kw):
            return False, [FOLDER]

        async def examine_folder(self, *args, **kw):
            return 33, len(self.data)

        async def append(self, raw, *, mailbox, flags):
            self.raw.append(raw)
            self.data[10 + len(self.raw)] = str(BytesParser(policy=policy.default).parsebytes(raw)["Message-ID"])
            if self.timeout:
                raise TimeoutError
            return SimpleNamespace(result="OK", lines=[])

        async def uid(self, command, uid, *rest):
            assert uid != "2"
            if command == "EXPUNGE":
                del self.data[int(uid)]
            return SimpleNamespace(result="OK", lines=[])

    client = Drafts()

    @asynccontextmanager
    async def connect():
        yield client

    monkeypatch.setattr(service, "_imap", connect)
    monkeypatch.setattr(worker, "SETTLE", timedelta(0))
    async def sync():
        return await worker.sync_drafts(panel.sessions, tmp_path)

    dto = (await panel.http.post("new", json={"request_id":str(uuid4())})).json()
    key = dto["id"]

    async def edit(version, body):
        result = await panel.http.put(key, json=dict(version=version, to=[], cc=[], subject="", body=body))
        assert result.status_code == 200, result.text
    await sync()
    await edit(1, "   ")
    await sync()
    assert not client.raw
    await edit(2, "Unfinished")
    await edit(3, "Latest")
    await sync()
    assert set(client.data) == {2, 11} and len(client.raw) == 1
    assert b"Latest" in client.raw[0]
    headers = {uid: SimpleNamespace(message_id=mid) for uid, mid in client.data.items()}
    assert worker.mirrored_uids(tmp_path, "Drafts", 33, headers) == {11}
    assert not worker.mirrored_uids(tmp_path, "Drafts", 34, headers)
    assert not worker.mirrored_uids(tmp_path, "Other", 33, headers)
    client.timeout = True
    await edit(4, "Revision")
    assert await sync() == 1
    assert set(client.data) == {2, 11, 12}
    client.timeout = False
    await sync()
    await sync()
    assert set(client.data) == {2, 12} and len(client.raw) == 2
    await edit(5, "")
    await sync()
    assert set(client.data) == {2}
    await edit(6, "Discard me")
    await sync()
    assert set(client.data) == {2, 13}
    # Another client saved a different message with the same Message-ID at a new UID.
    client.data[23] = client.data.pop(13)
    await edit(7, "Next revision")
    await sync()
    assert set(client.data) == {2, 23, 14}
    await edit(8, "Changed epoch")
    client.examine_folder = AsyncMock(return_value=(44, 3))
    await sync()
    assert set(client.data) == {2, 23, 14, 15}
    client.select = AsyncMock(return_value=SimpleNamespace(
        result="OK", lines=[b"OK [UIDVALIDITY 44] UIDs valid", b"[READ-WRITE] OK"]))
    assert (await panel.http.delete(key, params={"version":9})).status_code == 204
    await sync()
    assert set(client.data) == {2, 23, 14} and not worker.mirrored_uids(tmp_path, "Drafts", 33, headers)
    panel.deliver.assert_not_awaited()

    # A bad receipt is isolated. Switching users must not clean up another account.
    (worker.directory(tmp_path) / f"{uuid4()}.json").write_bytes(b"bad")
    key = (await panel.http.post("new", json={"request_id":str(uuid4())})).json()["id"]
    fields = dict(to=["one@example.test"], cc=[], version=1, subject="Attachments", body="Read this")
    assert (await panel.http.put(key, json=fields)).status_code == 200
    assert (await upload(panel, key, 2)).status_code == 200
    await sync()
    assert set(client.data) == {2, 23, 14, 16}
    message = BytesParser(policy=policy.default).parsebytes(client.raw[-1])
    assert next(message.iter_attachments()).get_payload(decode=True) == b"sample"
    with monkeypatch.context() as context:
        context.setattr(service.settings, "app_auth_username", "another-user")
        await sync()
        assert 16 in client.data
    sent = await panel.http.post(key + "/send", json={"version":3})
    assert sent.json()["status"] == "sent"
    await sync()
    assert set(client.data) == {2, 23, 14}
    panel.deliver.assert_awaited_once()


def test_signature_empty_and_attachment_only():
    draft = SimpleNamespace(version=2, mode="new", to=[], cc=[], bcc=[], subject="", body="\n-- \nName",
                            uploads=[], attachment_ids=[])
    assert not worker.has_content(draft, "\n\n-- \nName")
    draft.uploads = ["file"]
    assert worker.has_content(draft, "\n\n-- \nName")
