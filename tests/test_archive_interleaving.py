"""An IMAP response in flight must not block or undo explicit panel commands."""

import asyncio
from copy import copy
from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace_read
from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.mail import archive
from test_archive_filing import checklist  # noqa: F401
from test_archive_first_workspace import FixtureMailbox, panel  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("method,paused_folder,move", [
    ("all_folder_headers", "INBOX", False),
    ("archive_uid_flags", "INBOX", False),
    ("archive_uid_flags", "INBOX", True),
    ("archive_uid_flags", "Filed", True),  # Stale destination listing must not prune the new UID.
    ("browse_folder_uid_headers", "INBOX", True),
    ("fetch_folder_messages_full", "INBOX", True),
])
async def test_user_commands_during_fetch(checklist, panel, monkeypatch, tmp_path, method, paused_folder, move):
    c = checklist
    email_id = c.anchor["email_id"]
    c.http._transport.app.include_router(workspace_read.router, prefix="/workspace")
    monkeypatch.setattr(workspace_read, "workspace_archive", c.state)

    async def seen(folder, validity, uid):
        assert (folder.path, validity, uid) == ("INBOX", 15, 1)
        header, raw = c.mail.messages["INBOX"][uid]
        c.mail.messages["INBOX"][uid] = replace(header, unread=False), raw

    c.mail.mark_folder_uid_seen = seen
    # Independent connections share server data but never the selected folder.
    incoming = method in {"browse_folder_uid_headers", "fetch_folder_messages_full"}
    if incoming:
        c.mail.add("INBOX", 2, "incoming", 5)
    scanner = FixtureMailbox() if method == "all_folder_headers" else copy(c.mail)
    scanner.messages, scanner.epochs = c.mail.messages, c.mail.epochs
    fetch = getattr(scanner, method)
    paused, resume = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        response = await fetch(*args, **kwargs)
        if scanner.selected == paused_folder and not paused.is_set():
            paused.set()
            await resume.wait()
        return response

    setattr(scanner, method, delayed)

    sessions = async_sessionmaker(panel[-1], expire_on_commit=False)

    async def scan():
        async with sessions() as db:
            await archive.sync_imap_archive(scanner, db, tmp_path)

    task = asyncio.create_task(scan())
    try:
        # Keep the stale response withheld until after all writes have completed.
        async with asyncio.timeout(5):
            await paused.wait()
            opened = await c.http.get("archive/thread", params={"path": "INBOX", "email_id": email_id})
            opened.raise_for_status()
            read = await c.http.post("message-read", json={"folder": "INBOX", "archive_id": email_id})
            assert read.json() == {"is_read": True, "imap": "synced"}
            marker = await c.http.patch(f"http://test/emails/{email_id}/follow-up", json={"follow_up": "todo"})
            assert marker.json() == {"id": email_id, "follow_up": "todo"}
            if move:
                filed = await c.http.post(f"archive/{email_id}/move", json={
                    "source_folder": "INBOX", "destination_folder": "Filed",
                })
                assert filed.json() == {"status": "moved", "scope": "archive_and_imap"}
    finally:
        resume.set()
        await asyncio.wait_for(task, timeout=5)

    folder, uid = ("Filed", 3) if move else ("INBOX", 1)
    assert archive.archive_status["errors"] == 0
    assert c.calls == ([("INBOX", 1)] if move else [])
    async with c.sessions() as db:
        email = await db.get(Email, email_id)
        assert email.is_read and email.follow_up == "todo"
        link, = await db.scalars(select(EmailMailbox).where(EmailMailbox.email_id == email_id))
        assert (link.folder, link.uid, link.is_read) == (folder, uid, True)
        row, = await db.scalars(select(ArchivedFolderMembership).where(ArchivedFolderMembership.email_id == email_id))
        assert (row.folder, row.is_read) == (folder, True)
    snapshot = c.state.snapshot
    assert snapshot.index.live_uids[folder][uid].id == email_id
    assert snapshot.index.by_folder[folder][email_id].is_read
    assert snapshot.coverage["INBOX"].unread == int(incoming)
    if incoming:
        assert snapshot.index.live_uids["INBOX"][2].id != email_id
    if move:
        assert email_id not in snapshot.index.by_folder.get("INBOX", {})
        assert snapshot.coverage["Filed"].total == 2


@pytest.mark.asyncio
async def test_external_move_during_recheck_uses_actual_order(panel, monkeypatch):
    mail, sync, state, _, _, _ = panel
    mail.add("INBOX", 1, "original", 1)
    await sync()
    examine = mail.examine_folder
    visits = []

    async def reorder(folder):
        if folder.path == "Filed" and "Filed" not in visits:
            async with archive.archive_folder_lock:
                archive.archive_folder_lock.affect("INBOX")
        if folder.path == "INBOX" and visits.count("INBOX") == 1:
            header, raw = mail.messages["INBOX"].pop(1)
            mail.messages["Filed"][2] = replace(header, uid=2), raw
        visits.append(folder.path)
        return await examine(folder)

    monkeypatch.setattr(mail, "examine_folder", reorder)
    await sync()
    assert visits[:4] == ["INBOX", "Filed", "Empty", "INBOX"]
    assert visits.count("Filed") >= 2
    assert not state.snapshot.index.by_folder.get("INBOX")
    assert state.snapshot.index.live_uids["Filed"][2].id == 1


@pytest.mark.asyncio
async def test_filing_cursor_cannot_advance_during_partial_import(panel, monkeypatch):
    from src.mail import filing_worker

    mail, sync, _, _, _, _ = panel
    mail.add("INBOX", 1, "first", 1)
    mail.add("INBOX", 2, "second", 2)
    fetch = mail.fetch_folder_messages_full
    seen = []

    async def partial(uids):
        if uids == {1}:
            seen.append(1)
            # Even a previous ready catalog must not allow a cursor lookup.
            assert not await filing_worker.run_filing_batch(None)
        return await fetch(uids)

    monkeypatch.setattr(mail, "fetch_folder_messages_full", partial)
    await sync()
    assert seen == [1]
    assert archive.archive_status["state"] == "ready"
    assert archive.archive_folder_lock.filing_ready


@pytest.mark.asyncio
async def test_unrelated_move_keeps_partial_import_visible(checklist, panel, tmp_path):
    c = checklist
    scanner = copy(c.mail)
    scanner.add("INBOX", 9, "new", 5)
    examine = scanner.examine_folder
    observed = []

    async def during_import(folder):
        if folder.path == "Empty" and not observed:
            email_id = c.state.snapshot.index.live_uids["Filed"][2].id
            response = await c.http.post(f"archive/{email_id}/move", json={
                "source_folder": "Filed", "destination_folder": "Empty",
            })
            assert response.status_code == 200
            observed.append(c.state.snapshot.index)
        return await examine(folder)

    scanner.examine_folder = during_import
    sessions = async_sessionmaker(panel[-1], expire_on_commit=False)
    async with sessions() as db:
        await archive.sync_imap_archive(scanner, db, tmp_path)
    assert archive.archive_status["state"] == "ready"
    assert len(observed) == 1 and observed[0] is not None
    assert 9 in observed[0].live_uids["INBOX"]
    assert not c.state.snapshot.index.by_folder.get("Filed")
    assert c.state.snapshot.coverage["Empty"].total == 1
