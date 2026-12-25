import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import emails, workspace
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.mail import archive, archive_workspace, draft_worker
from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder


class FixtureMailbox:
    def __init__(self):
        self.messages = {"INBOX": {}, "Filed": {}, "Empty": {}}
        self.epochs = dict.fromkeys(self.messages, 15)
        self.failed = None
        self.reads = []

    def add(self, folder, uid, name, day, *, refs=(), unread=True, own_name=None, topic=None, receipt_day=None):
        message = EmailMessage(policy=policy.SMTP)
        own = f"<{own_name or name}@example.test>"
        parents = tuple(f"<{ref}@example.test>" for ref in refs)
        message["Message-ID"] = own
        message["Subject"] = topic or f"Synthetic {name}"
        message["Date"] = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)
        message["From"] = "sender@example.test"
        message["To"] = "reader@example.test"
        if refs:
            message["References"] = " ".join(parents)
            message["In-Reply-To"] = parents[-1]
        message.set_content(f"Original for {name}.")
        message.add_alternative(f"<p>{name}</p>", subtype="html")
        receipt = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=receipt_day if receipt_day is not None else day)
        header = FolderHeader(uid, str(message["Subject"]), str(message["From"]), receipt,
                              unread, own, (*parents, own))
        wire = message.as_bytes()
        self.messages[folder][uid] = header, wire
        return wire

    async def discover_move_folders(self):
        return True, [MailboxFolder(folder, "/", True) for folder in self.messages]

    async def examine_folder(self, folder):
        self.selected = folder.path
        if self.selected == self.failed:
            raise ConnectionError
        return self.epochs[self.selected], len(self.messages[self.selected])

    async def archive_uid_flags(self, total):
        self.reads.append(("flags", self.selected, total))
        return {uid: h.unread for uid, (h, _) in self.messages[self.selected].items()}

    async def browse_folder_uid_headers(self, uids):
        self.reads.append(("headers", self.selected, tuple(uids)))
        return [self.messages[self.selected][uid][0] for uid in uids]

    async def all_folder_headers(self, total):
        self.reads.append(("full", self.selected, total))
        return [header for header, _ in self.messages[self.selected].values()]

    async def fetch_folder_messages_full(self, uids):
        return [(uid, self.messages[self.selected][uid][1]) for uid in uids]


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    app = FastAPI()
    app.include_router(workspace.router, prefix="/workspace")
    app.include_router(emails.router, prefix="/emails")

    async def database():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database
    for key, value in {"imap_enabled": True, "imap_move_enabled": True, "mail_sync_on_start": True,
                       "mail_storage_path": str(tmp_path)}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(archive, "archive_status", archive.archive_status.copy())
    monkeypatch.setattr(workspace, "archive_status", archive.archive_status)
    monkeypatch.setattr(archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=3 * 1024**3)))
    state = archive_workspace.WorkspaceArchive()
    monkeypatch.setattr(archive, "workspace_archive", state)
    monkeypatch.setattr(emails, "workspace_archive", state)
    monkeypatch.setattr(workspace, "workspace_archive", state)
    calls = []

    @asynccontextmanager
    async def offline(**kwargs):
        calls.append("IMAP")
        raise HTTPException(503, detail="Fixture offline")
        yield

    monkeypatch.setattr(workspace, "imap_session", offline)
    mail = FixtureMailbox()

    async def sync():
        async with sessions() as db:
            await archive.sync_imap_archive(mail, db, tmp_path)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/workspace/") as http:
            yield mail, sync, state, http, calls, engine
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_incremental_scan_matches_full_without_reloading_known_headers(panel):
    mail, sync, state, _, _, _ = panel
    mail.add("INBOX", 1, "original", 1)
    mail.add("INBOX", 2, "duplicate", 2, own_name="original")
    h, raw = mail.messages["INBOX"][2]
    mail.messages["INBOX"][2] = replace(h, sent_at=h.received_at), raw
    await sync()
    first = state.snapshot.index
    assert ("full", "INBOX", 2) in mail.reads
    mail.reads.clear()
    await sync()
    assert first is state.snapshot.index
    assert [r for r in mail.reads if r[1] == "INBOX"] == [("flags", "INBOX", 2)]
    # Same size, new UID and a changed Seen flag. Preserve the real Date
    # and Message-ID for the original stored under a sha256 key.
    del mail.messages["INBOX"][1]
    mail.messages["INBOX"][2] = replace(h, sent_at=h.received_at, unread=False), raw
    mail.add("INBOX", 5, "reply", 3, refs=("original",))
    mail.reads.clear()
    await sync()
    assert [r for r in mail.reads if r[1] == "INBOX"] == [
        ("flags", "INBOX", 2), ("headers", "INBOX", (5,))]
    quick = state.snapshot
    assert set(quick.index.live_uids["INBOX"]) == {2, 5}
    assert quick.coverage["INBOX"].unread == 1
    assert h.received_at in quick.index.sent_dates.values()
    state.invalidate()
    del mail._archive_headers
    await sync()
    full = state.snapshot
    assert full.coverage == quick.coverage
    assert full.index.own_ids == quick.index.own_ids
    assert full.index.sent_dates == quick.index.sent_dates
    assert full.index.groups == quick.index.groups
    assert full.index.unread == quick.index.unread
    mail.epochs["INBOX"] += 1
    mail.reads.clear()
    await sync()
    assert ("full", "INBOX", 2) in mail.reads
    assert state.snapshot.coverage["INBOX"].validity == 16


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["flags", "new", "unstable", "account"])
async def test_archive_rechecks_on_unknown_identity_or_partial_read(panel, monkeypatch, cause):
    mail, sync, state, _, _, _ = panel
    mail.add("INBOX", 1, "original", 1)
    await sync()
    mail.reads.clear()
    mail.add("INBOX", 2, "new", 2)
    if cause == "account":
        monkeypatch.setattr(mail, "username", "other@example.test", raising=False)
    if cause == "flags":
        async def partial(total):
            return {1: False}
        mail.archive_uid_flags = partial
    if cause == "new":
        async def missing(uids):
            return []
        mail.browse_folder_uid_headers = missing
    if cause == "unstable":
        mail.archive_selection_intact = False
    await sync()
    assert ("full", "INBOX", 2) in mail.reads
    assert state.snapshot.coverage["INBOX"].unread == 2
    assert set(state.snapshot.index.live_uids["INBOX"]) == {1, 2}


@pytest.mark.asyncio
async def test_partial_flags_then_failed_full_scan_keeps_live_links(panel, monkeypatch):
    from sqlalchemy import select
    mail, sync, state, _, _, engine = panel
    mail.add("INBOX", 1, "one", 1)
    mail.add("INBOX", 2, "two", 2)
    mail.add("Filed", 3, "elsewhere", 3)
    await sync()
    del mail.messages["Filed"]
    previous = state.snapshot

    async def partial(total):
        return {1: False}

    async def incomplete(total):
        return [mail.messages["INBOX"][1][0]] if total else []

    with monkeypatch.context() as m:
        m.setattr(mail, "archive_uid_flags", partial)
        m.setattr(mail, "all_folder_headers", incomplete)
        await sync()
        assert archive.archive_status["errors"] == 1
        assert state.snapshot is previous
        async with async_sessionmaker(engine)() as db:
            assert set(await db.scalars(select(archive.EmailMailbox.uid))) == {1, 2, 3}
    mail.reads.clear()
    await sync()
    assert ("full", "INBOX", 2) in mail.reads
    assert archive.archive_status["errors"] == 0


@pytest.mark.asyncio
async def test_epoch_change_during_new_original_aborts_import(panel, tmp_path, monkeypatch):
    from sqlalchemy import select
    mail, sync, state, _, _, engine = panel
    mail.add("INBOX", 1, "original", 1)
    await sync()
    previous = state.snapshot
    mail.add("INBOX", 2, "new", 2)
    fetch = mail.fetch_folder_messages_full

    async def invalidated(uids):
        rows = await fetch(uids)
        mail.archive_selection_changed = True
        return rows

    with monkeypatch.context() as m:
        m.setattr(mail, "archive_selection_changed", False, raising=False)
        m.setattr(mail, "fetch_folder_messages_full", invalidated)
        await sync()
        assert state.snapshot is previous
        assert len(list(tmp_path.rglob("*.eml"))) == 1
        async with async_sessionmaker(engine)() as db:
            assert list(await db.scalars(select(archive.EmailMailbox.uid))) == [1]
    await sync()
    assert set(state.snapshot.index.live_uids["INBOX"]) == {1, 2}


@pytest.mark.asyncio
async def test_editor_mirrors_do_not_invalidate_the_archive(panel, tmp_path, monkeypatch):
    mail, sync, state, http, calls, _ = panel
    mail.add("INBOX", 1, "root", 1)
    mail.add("Filed", 2, "reply", 2, refs=("root",))
    mail.messages["Drafts"] = {}
    mail.epochs["Drafts"] = 15
    mail.add("Drafts", 3, "external", 2)
    discover = mail.discover_move_folders

    async def with_drafts():
        enabled, folders = await discover()
        return enabled, [replace(f, kind="drafts") if f.path == "Drafts" else f for f in folders]

    monkeypatch.setattr(mail, "discover_move_folders", with_drafts)
    await sync()
    index = state.snapshot.index
    assert index is not None
    directory = draft_worker.directory(tmp_path)
    directory.mkdir(parents=True)
    path = directory / (str(uuid4()) + ".json")

    def save(uid):
        mail.add("Drafts", uid, "editor", 3, unread=False)
        header, raw = mail.messages["Drafts"][uid]
        marker = f"<draft-{uuid4().hex}@mail-agent.invalid>"
        mail.messages["Drafts"][uid] = replace(header, message_id=marker, identifiers=(marker,)), raw
        return draft_worker.Receipt(version=uid, message_id=marker, folder="Drafts", epoch=15, uid=uid)

    async def still_open():
        await sync()
        assert state.snapshot.index is index
        catalog = (await http.get("folders", params={"archive_first":True, "unread":"deferred"})).json()
        assert {f["path"] for f in catalog["folders"]} == set(mail.messages)
        assert all(not f["archive_only"] for f in catalog["folders"])
        assert not catalog.get("archive_provisional")
        for folder in ("INBOX", "Drafts"):
            page = (await http.get("folders/threads", params={"archive_first":True, "path":folder})).json()
            assert page["uid_validity"] == 15 and page["total"] == 1
        assert set(index.live_uids["Drafts"]) == {3}
        assert not calls

    first = save(4)
    draft_worker._record(path, draft_worker.Copies(current=first))
    await still_open()
    second = save(5)
    draft_worker._record(path, draft_worker.Copies(current=first, pending=second.model_copy(update={"uid":None})))
    await still_open()
    del mail.messages["Drafts"][4]
    draft_worker._record(path, draft_worker.Copies(current=second))
    await still_open()
    del mail.messages["Drafts"][5]
    draft_worker._record(path, None)
    await still_open()
    # A different UID reusing a previous Message-ID is an external draft.
    draft_worker._record(path, draft_worker.Copies(current=second))
    mail.add("Drafts", 6, "external-copy", 4)
    header, raw = mail.messages["Drafts"][6]
    mail.messages["Drafts"][6] = replace(header, message_id=second.message_id), raw
    await sync()
    assert set(state.snapshot.index.live_uids["Drafts"]) == {3, 6}


@pytest.mark.asyncio
async def test_files_are_per_original_across_folders_and_indexed_without_mime_reads(panel, monkeypatch):
    mail, sync, _, http, calls, _ = panel
    for folder, uid, name in (("INBOX", 1, "root"), ("Filed", 2, "reply")):
        mail.add(folder, uid, name, uid, refs=("root",) if uid == 2 else ())
        header, raw = mail.messages[folder][uid]
        message = BytesParser(policy=policy.default).parsebytes(raw)
        message.add_attachment(b"logo", maintype="image", subtype="png", filename="logo.png",
                               disposition="inline", cid="<logo>")
        if uid == 2:
            for filename in ("invoice.pdf", "second.pdf"):
                message.add_attachment(b"invoice", maintype="application", subtype="pdf", filename=filename)
        mail.messages[folder][uid] = header, message.as_bytes()
    await sync()
    with monkeypatch.context() as m:
        m.setattr(workspace, "read_verified_original", lambda *args, **kwargs: pytest.fail("read MIME on list"))
        row, = (await http.get("folders/threads", params={"path": "INBOX", "archive_first": True})).json()["threads"]
    file_message, = row["attachment_messages"]
    assert file_message["uid"] == 2 and file_message["folder"] == "Filed"
    response = await http.get("archive/thread", params={"path": "INBOX", "email_id": row["archive_id"]})
    root, reply = response.json()["messages"]
    assert root["has_attachments"] is False
    assert reply["has_attachments"] is True and reply["archive_id"] == file_message["archive_id"]
    assert not calls

    @asynccontextmanager
    async def live_session():
        yield mail

    async def live_headers(total, offset):
        return [mail.messages["INBOX"][1][0]]

    async def live_structures(uids):
        calls.append(uids)
        return set()

    monkeypatch.setattr(workspace, "imap_session", live_session)
    mail.browse_received_headers = live_headers
    mail.browse_attachment_uids = live_structures
    params = {"path": "INBOX", "live_only": True, "counts": "deferred"}
    live, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert live["attachment_messages"] == [file_message]
    assert not calls
    mail.epochs["INBOX"] += 1
    changed, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert not changed["attachment_messages"] and calls == [{1}]


@pytest.mark.asyncio
async def test_follow_up_is_per_original_and_survives_sync_trash_restore(panel):
    mail, sync, state, http, imap_calls, _ = panel
    mail.add("INBOX", 1, "root", 1)
    mail.add("Filed", 2, "reply", 2, refs=("root",))
    mail.add("Empty", 3, "unrelated", 3)
    await sync()

    async def thread_row(path):
        response = await http.get("folders/threads", params={"path": path, "archive_first": "true"})
        return response.json()["threads"][0]

    root = await thread_row("INBOX")
    reply = await thread_row("Filed")
    assert root["body_preview"] == "Original for root."
    assert reply["body_preview"] == "Original for reply."
    other_revision = (await thread_row("Empty"))["archive_revision"]
    flag_url = f"http://test/emails/{reply['archive_id']}/follow-up"
    revision = reply["archive_revision"]
    index = state.snapshot.index
    for status in ("todo", "in_progress", "done"):
        assert (await http.patch(flag_url, json={"follow_up": status})).json() == {
            "id": reply["archive_id"], "follow_up": status,
        }
        assert state.snapshot.index is index
        detail = (await http.get("archive/thread", params={"path": "INBOX", "email_id": root["archive_id"]})).json()
        assert [msg["follow_up"] for msg in detail["messages"]] == [None, status]
        assert detail["archive_revision"] != revision
        revision = detail["archive_revision"]
        assert (await thread_row("Filed"))["archive_revision"] == revision
        assert (await thread_row("Empty"))["archive_revision"] == other_revision
        await http.patch(flag_url, json={"follow_up": status})
        assert (await thread_row("Filed"))["archive_revision"] == revision
    for invalid in ({}, {"follow_up": "other"}):
        assert (await http.patch(flag_url, json=invalid)).status_code == 422

    del mail.messages["Filed"][2]
    await sync()
    email_url = f"http://test/emails/{reply['archive_id']}"
    assert (await http.get(email_url)).json()["follow_up"] == "done"
    assert (await http.delete(email_url)).status_code == 200
    assert (await http.patch(flag_url, json={"follow_up": None})).status_code == 404
    await http.post("http://test/emails/archive-restore", json={"email_ids": [reply["archive_id"]]})
    assert (await http.get(email_url)).json()["follow_up"] == "done"
    assert (await http.patch(flag_url, json={"follow_up": None})).json()["follow_up"] is None
    assert not imap_calls


@pytest.mark.asyncio
async def test_direct_link_opens_exact_archived_thread_after_remote_removal(panel):
    mail, sync, _, http, imap_calls, _ = panel
    mail.add("INBOX", 2, "root", 1)
    mail.add("Filed", 3, "reply", 2, refs=("root",))
    mail.add("Empty", 4, "unrelated", 3)
    await sync()

    items = (await http.get("folders/threads", params={"path": "Filed", "archive_first": "true"})).json()
    anchor = items["threads"][0]["archive_id"]
    del mail.messages["Filed"][3]
    await sync()
    url = f"archive/linked-thread?email_id={anchor}"
    detail = await http.get(url)
    assert detail.status_code == 200
    messages = detail.json()["messages"]
    assert [(item["folder"], item["subject"]) for item in messages] == [
        ("INBOX", "Synthetic root"), ("Filed", "Synthetic reply"),
    ]
    assert messages[-1]["archive_id"] == anchor and messages[-1]["uid"] is None
    assert (await http.delete(f"http://test/emails/{anchor}")).status_code == 200
    assert (await http.get(url)).status_code == 404
    assert (await http.get("archive/linked-thread?email_id=2147483648")).status_code == 422
    assert not imap_calls


@pytest.mark.asyncio
async def test_local_deletion_and_restore_at_unchanged_imap_uid(panel):
    mail, sync, state, http, _, _ = panel
    mail.add("INBOX", 2, "root", 1)
    mail.add("Filed", 3, "other", 2)
    await sync()
    params = {"archive_first": "true", "path": "INBOX", "uid_validity": 15, "uids": "2"}
    before = (await http.get("folders/messages", params=params)).json()
    previous_id = before["messages"][0]["archive_id"]
    removed = await http.delete(f"http://test/emails/{previous_id}")
    assert removed.status_code == 200
    await sync()
    assert (await http.get("folders/messages", params=params)).status_code == 404
    trash = (await http.get("archive/trash")).json()
    assert trash["total"] == 1
    assert (trash["emails"][0]["id"], trash["emails"][0]["folders"]) == (previous_id, ["INBOX"])
    state.invalidate()
    hidden = await http.get("folders/threads", params={"path": "INBOX", "archive_first": "true"})
    assert hidden.status_code == 200 and not hidden.json()["threads"]
    await sync()
    restored = await http.post("http://test/emails/archive-restore", json={"email_ids": [previous_id]})
    assert restored.status_code == 200
    after = (await http.get("folders/messages", params=params)).json()
    rebuilt, = after["messages"]
    assert rebuilt["archive_id"] == previous_id and rebuilt["body_text"].strip() == "Original for root."


@pytest.mark.asyncio
async def test_offline_navigation_includes_late_reply_and_detached_original(panel, monkeypatch):
    mail, sync, state, http, calls, engine = panel
    original = mail.add("INBOX", 1, "root", 1)
    detached = mail.add("Filed", 2, "filed", 2, refs=("root",), unread=False)
    await sync()
    initial = state.snapshot
    await sync()
    assert state.snapshot.index is initial.index
    del mail.messages["Filed"][2]
    mail.add("Filed", 3, "late", 3, refs=("root", "filed"))
    await sync()
    assert state.snapshot.index is not initial.index
    good = state.snapshot
    mail.failed = "Filed"
    await sync()
    assert state.snapshot is good

    queries = []
    event.listen(engine.sync_engine, "before_cursor_execute",
                 lambda conn, cursor, statement, params, context, many: queries.append(statement))
    monkeypatch.setattr(workspace, "read_verified_original",
                        lambda *args, **kwargs: pytest.fail("plain archived HTML must not parse all MIME"))
    params = {"archive_first": "true"}
    for _ in range(2):
        catalog = (await http.get("folders", params={**params, "unread": "deferred"})).json()
        assert catalog["move_enabled"] is True
        assert not catalog["unread_deferred"]
        assert catalog["archive"]["state"] == "error"
        assert all(f["archive_ready"] and f["archive_synced_at"] for f in catalog["folders"])
        assert {f["path"]: f["unread_count"] for f in catalog["folders"]} == {"INBOX": 1, "Filed": 1, "Empty": 0}
        assert (await http.get("folders/threads", params={**params, "path": "Empty"})).json()["threads"] == []
        page = (await http.get("folders/threads", params={**params, "path": "INBOX"})).json()
        row, = page["threads"]
        assert page["archived"] and row["uids"] == [1] and row["message_count"] == 3
        result = (await http.get("folders/messages", params={**params, "path": "INBOX", "uid_validity": 15,
                                                              "uids": "1"})).json()
        assert result["partial"] is False
        root, filed, late = result["messages"]
        assert [m["subject"] for m in (root, filed, late)] == ["Synthetic root", "Synthetic filed", "Synthetic late"]
        assert root["body_text"].strip() == "Original for root." and late["folder"] == "Filed"
        assert filed["folder"] == "Filed" and filed["uid"] is None and filed["mailbox_locations"] == []
        assert all(m["original_available"] and m["move_anchor"] is None for m in result["messages"])
        for item, wire in ((root, original), (filed, detached)):
            assert (await http.get(f"archive/{item['archive_id']}/original")).content == wire
    assert not calls
    assert not any("email_mailboxes" in sql.lower() for sql in queries)


@pytest.mark.asyncio
async def test_archived_folder_survives_remote_folder_removal_and_uid_reuse(panel):
    mail, sync, state, http, calls, _ = panel
    mail.add("Filed", 2, "root", 1)
    mail.add("INBOX", 4, "reply", 2, refs=("root",))
    await sync()
    del mail.messages["Filed"]
    await sync()
    params = {"archive_first": "true", "path": "Filed"}
    catalog = (await http.get("folders", params={"archive_first": "true"})).json()
    folder = next(f for f in catalog["folders"] if f["path"] == "Filed")
    assert folder["archive_only"] and not folder["move_target"] and folder["unread_count"] == 1
    row, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert row["uids"] == [] and row["archive_ids"] == [row["archive_id"]]
    selected = {"path": "Filed", "email_id": row["archive_id"]}
    result = (await http.get("archive/thread", params=selected)).json()
    root, reply = result["messages"]
    assert root["subject"] == "Synthetic root" and root["uid"] is None and root["folder"] == "Filed"
    assert reply["subject"] == "Synthetic reply" and reply["folder"] == "INBOX"
    # Invalidating the verified server catalog must not hide an archive-only folder.
    assert not catalog.get("archive_provisional")
    state.invalidate()
    fallback = (await http.get("folders", params={"archive_first": "true", "unread": "deferred"})).json()
    assert fallback["archive_provisional"] and fallback["reader_account_context"]
    result = (await http.get("archive/thread", params=selected)).json()
    assert [r["subject"] for r in result["messages"]] == ["Synthetic root", "Synthetic reply"]
    assert not calls
    mail.messages["Filed"] = {}
    mail.epochs["Filed"] += 1
    mail.add("Filed", 2, "new", 3)
    await sync()
    rows = (await http.get("folders/threads", params=params)).json()["threads"]
    assert len(rows) == 2
    result = (await http.get("archive/thread", params=selected)).json()
    assert [r["subject"] for r in result["messages"]] == ["Synthetic root", "Synthetic reply"]


@pytest.mark.asyncio
@pytest.mark.parametrize("src,dst", (("Filed", "INBOX"), ("INBOX", "Filed"), ("INBOX", "Archive"), ("Sent", "Filed")))
async def test_remote_move_reconciles_after_failed_scan(panel, src, dst):
    mail, sync, _, http, _, _ = panel
    for path in (src, dst):
        mail.messages.setdefault(path, {})
        mail.epochs[path] = 15
    mail.add(src, 2, "message", 1)
    await sync()
    async def thread_ids(path):
        response = await http.get("folders/threads", params={"archive_first": "true", "path": path})
        return [r["archive_id"] for r in response.json()["threads"]]
    original, = await thread_ids(src)
    header, wire = mail.messages[src].pop(2)
    mail.messages[dst][9] = replace(header, uid=9), wire
    mail.failed = "Empty"
    await sync()
    # Folder scans committed independently; only a complete pass may retire the source.
    mail.failed = None
    await sync()
    assert await thread_ids(src) == []
    assert await thread_ids(dst) == [original]
    assert (await http.get(f"archive/{original}/original")).content == wire
    await sync()
    assert await thread_ids(dst) == [original]


@pytest.mark.asyncio
@pytest.mark.parametrize("source_first", (False, True))
@pytest.mark.parametrize("advertise_uidnext", (False, True))
async def test_external_move_during_scan_keeps_original_baseline(panel, monkeypatch, source_first, advertise_uidnext):
    mail, sync, _, http, _, _ = panel
    src, dst = ("INBOX", "Filed") if source_first else ("Filed", "INBOX")
    mail.add(src, 2, "message", 1)
    if not source_first:
        mail.add(dst, 1, "other", 2)
    await sync()
    original_examine = mail.examine_folder
    observed = []
    high_water = {path: max(rows, default=0) + 1 for path, rows in mail.messages.items()}

    async def examine(folder):
        if folder.path == "Filed" and folder.path not in observed:
            header, raw = mail.messages[src].pop(2)
            mail.messages[dst][9] = replace(header, uid=9), raw
            # Keep EXISTS unchanged in the already-scanned folder. UIDNEXT
            # (or a header recheck when unavailable) still catches the MOVE.
            if source_first:
                mail.add(src, 10, "new", 3)
            else:
                del mail.messages[dst][1]
        observed.append(folder.path)
        if advertise_uidnext:
            high_water[folder.path] = max(high_water[folder.path], max(mail.messages[folder.path], default=0) + 1)
            mail.last_examine_uidnext = high_water[folder.path]
        return await original_examine(folder)

    monkeypatch.setattr(mail, "examine_folder", examine)
    await sync()
    async def matches(path):
        result = await http.get("folders/threads", params={"path": path, "archive_first": "true", "q": "Synthetic message"})
        return result.json()["threads"]
    assert await matches(src) == []
    moved, = await matches(dst)
    assert moved["uids"] == [9]
    assert observed.count("INBOX") >= 2
    observed.clear()
    monkeypatch.setattr(mail, "examine_folder", original_examine)
    async def count_idle_calls(folder):
        observed.append(folder.path)
        return await original_examine(folder)
    monkeypatch.setattr(mail, "examine_folder", count_idle_calls)
    await sync()
    assert observed == list(mail.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ("copy-then-expunge", "trash", "junk", "all", "reset", "different-original",
                                    "two-destinations", "duplicate-uids", "duplicate-target"))
async def test_uncertain_transitions_keep_source_membership(panel, change):
    mail, sync, _, http, _, _ = panel
    src = "INBOX"
    dst = {"trash": "Trash", "junk": "Spam", "all": "All Mail"}.get(change, "Filed")
    mail.messages.setdefault(dst, {})
    mail.epochs[dst] = 15
    mail.add(src, 2, "message", 1)
    header, wire = mail.messages[src][2]
    if change == "duplicate-uids":
        mail.messages[src][3] = replace(header, uid=3), wire
    await sync()
    if change == "reset":
        mail.epochs[src] += 1
    if change == "different-original":
        mail.add(dst, 9, "different", 2, own_name="message")
    else:
        mail.messages[dst][9] = replace(header, uid=9), wire
    if change == "two-destinations":
        mail.messages["Empty"][4] = replace(header, uid=4), wire
    if change == "duplicate-target":
        mail.messages[dst][10] = replace(header, uid=10), wire
    if change == "copy-then-expunge":
        await sync()
    mail.messages[src].clear()
    await sync()
    page = (await http.get("folders/threads", params={"archive_first": "true", "path": src})).json()
    row, = page["threads"]
    assert row["uids"] == [] and row["subject"] == "Synthetic message"
    assert (await http.get(f"archive/{row['archive_id']}/original")).content == wire


@pytest.mark.asyncio
async def test_coverage_epoch_flags_bounds_and_explicit_live(panel, monkeypatch):
    mail, sync, state, http, calls, _ = panel
    params = {"archive_first": "true", "path": "INBOX"}
    assert (await http.get("folders/threads", params=params)).status_code == 503
    mail.add("INBOX", 1, "first", 1)
    await sync()
    before = state.snapshot
    mail.add("INBOX", 1, "first", 1, unread=False)
    await sync()
    assert state.snapshot.index is not before.index
    page = (await http.get("folders/threads", params=params)).json()
    assert page["threads"][0]["unread"] is False
    mail.epochs["INBOX"] += 1
    await sync()
    assert (await http.get("folders/messages", params={**params, "uids": "1", "uid_validity": 15})).status_code == 409
    assert (await http.get("folders/messages", params={**params, "uids": "77", "uid_validity": 16})).status_code == 404
    assert (await http.get("folders/threads", params={**params,"live_only": "true"})).status_code == 503
    with monkeypatch.context() as change:
        change.setattr(settings, "imap_user", "another-user")
        assert (await http.get("folders/threads", params=params)).status_code == 503
    state.invalidate()
    # The replaced original remains available through the persisted folder index.
    assert (await http.get("folders/threads", params=params)).json()["archived"] is True
    monkeypatch.setattr(archive_workspace, "MAX_LOCATIONS", 0)
    await sync()
    assert (await http.get("folders/threads", params=params)).status_code == 503
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_new_inbox_delivery_notifies_again_after_the_archive_index_is_readable(panel, monkeypatch):
    from src.mail.events import MailEvents

    mail, sync, state, http, _, _ = panel
    mail.add("INBOX", 1, "initial", 1)
    await sync()
    events = MailEvents()
    monkeypatch.setattr(archive, "mail_events", events)
    stream = events.stream()
    entered, resume = asyncio.Event(), asyncio.Event()
    publish = state.publish

    async def delayed_publish(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await publish(*args, **kwargs)

    async def inbox_uids():
        response = await http.get("folders/threads", params={"path": "INBOX", "archive_first": "true"})
        response.raise_for_status()
        return {uid for thread in response.json()["threads"] for uid in thread["uids"]}

    monkeypatch.setattr(state, "publish", delayed_publish)
    assert "event: sync" in await anext(stream)
    mail.add("INBOX", 2, "arrived", 2)
    scan = asyncio.create_task(sync())
    try:
        # A listener can react immediately to the committed original while
        # the list still serves the last complete folder index.
        await asyncio.wait_for(entered.wait(), 3)
        imported = await asyncio.wait_for(anext(stream), 1)
        assert "event: sync" in imported
        assert await inbox_uids() == {1}
        resume.set()
        await asyncio.wait_for(scan, 3)
        published = await asyncio.wait_for(anext(stream), 1)
        assert "event: sync" in published and published != imported
        assert await inbox_uids() == {1, 2}
    finally:
        resume.set()
        await asyncio.gather(scan, return_exceptions=True)
        await stream.aclose()


@pytest.mark.asyncio
async def test_quiet_scans_and_thread_scoped_revisions(panel, monkeypatch):
    mail, sync, _, http, calls, _ = panel
    notices = []
    monkeypatch.setattr(archive.mail_events, "changed", lambda: notices.append(True))
    mail.add("INBOX", 1, "root", 2, receipt_day=1)
    await sync()
    get = {"archive_first": "true", "path": "INBOX"}

    async def revision():
        return (await http.get("folders/threads", params=get)).json()["threads"][0]["archive_revision"]

    first = await revision()
    assert first and notices
    notices.clear()
    await sync()
    assert not notices and await revision() == first
    mail.add("Filed", 1, "unrelated", 4)
    await sync()
    assert notices and await revision() == first
    notices.clear()
    mail.add("Filed", 2, "reply", 1, refs=("root",), receipt_day=3)
    await sync()
    second = await revision()
    assert notices and second != first
    args = {**get, "uids": "1", "uid_validity": 15}
    result = (await http.get("folders/messages", params=args)).json()
    assert result["archive_revision"] == second
    reply, root = result["messages"]
    assert [reply["subject"], root["subject"]] == ["Synthetic reply", "Synthetic root"]
    assert reply["sent_at"].startswith("2026-01-02") and reply["received_at"].startswith("2026-01-04")
    notices.clear()
    mail.failed = "Filed"
    await sync()
    assert notices and await revision() == second
    notices.clear()
    await sync()
    assert not notices
    mail.failed = None
    await sync()
    assert notices
    assert not calls
    # Existing history-only mode must never hydrate MIME or fall back to archive.
    assert (await http.get("folders/messages", params={**args, "layout": "history"})).status_code == 503


@pytest.mark.asyncio
async def test_distinct_originals_with_reused_id_stay_separate(panel):
    mail, sync, _, http, _, _ = panel
    mail.add("INBOX", 1, "one", 1, own_name="reused", topic="Same subject")
    mail.add("INBOX", 2, "two", 2, own_name="reused", topic="Same subject")
    await sync()
    params = {"archive_first": "true", "path": "INBOX"}
    rows = (await http.get("folders/threads", params=params)).json()["threads"]
    assert len(rows) == 2 and all(r["message_count"] == 1 for r in rows)
    details = []
    for row in rows:
        result = await http.get("folders/messages", params={**params, "uid_validity": 15, "uids": row["uids"][0]})
        item, = result.json()["messages"]
        details.append(item["body_text"].strip())
    assert set(details) == {"Original for one.", "Original for two."}
