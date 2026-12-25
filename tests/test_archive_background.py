"""Regression coverage for background parsing, stale results and large flag batches."""
import asyncio
import threading
from dataclasses import replace

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.mail import archive, mail_work
from test_archive_first_workspace import panel  # noqa: F401


@pytest.mark.asyncio
async def test_writer_can_move_mail_during_decode_and_discard_obsolete_result(panel, monkeypatch, tmp_path):
    mail, sync, state, _, _, _ = panel
    mail.add("INBOX", 1, "moving", 1)
    decode = archive._decode_original
    loop = asyncio.get_running_loop()
    paused = asyncio.Event()
    release = threading.Event()

    def hold(raw):
        assert threading.get_ident() != main_thread
        loop.call_soon_threadsafe(paused.set)
        assert release.wait(5)
        return decode(raw)

    main_thread = threading.get_ident()
    monkeypatch.setattr(archive, "_decode_original", hold)
    task = asyncio.create_task(sync())
    try:
        async with asyncio.timeout(3):
            await paused.wait()
            async with archive.archive_folder_lock:
                archive.archive_folder_lock.affect("INBOX")
                mail.messages["INBOX"].clear()
    finally:
        release.set()
        await task
    assert archive.archive_status["state"] == "ready"
    assert not list(tmp_path.rglob("*.eml"))
    assert not state.snapshot.index.locations


@pytest.mark.asyncio
async def test_cancelled_work_holds_its_slot_until_the_thread_stops(monkeypatch):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    monkeypatch.setattr(mail_work, "_WORKERS", 1)
    monkeypatch.setattr(mail_work, "_MAX_WAITING", 1)

    def hold():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    job = asyncio.create_task(mail_work.run_mail_work(hold))
    try:
        await asyncio.wait_for(started.wait(), 3)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert mail_work._limits[loop].workers.locked()
        queued = asyncio.create_task(mail_work.run_mail_work(lambda: 42))
        await asyncio.sleep(0)
        assert not queued.done()
        with pytest.raises(ConnectionError, match="queue is full"):
            await mail_work.run_mail_work(lambda: 0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        queued = asyncio.create_task(mail_work.run_mail_work(lambda: 42))
    finally:
        release.set()
    assert await asyncio.wait_for(queued, 3) == 42


@pytest.mark.asyncio
async def test_bulk_flags_cross_page_boundary_and_preserve_membership(panel):
    mail, sync, state, _, _, engine = panel
    mail.add("INBOX", 1, "bulk", 1)
    head, raw = mail.messages["INBOX"][1]
    ids = range(1, 306)
    for i in ids:
        mail.messages["INBOX"][i] = replace(head, uid=i, message_id=f"<{i}@example.test>", unread=i % 2 == 0), raw
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        await db.execute(insert(Email), [
            dict(id=i, message_id=f"<{i}@example.test>", subject=f"Order {i}", sender=head.sender,
                 received_at=head.received_at, is_read=False) for i in ids])
        await db.execute(insert(EmailMailbox), [
            dict(email_id=i, folder="INBOX", uid_validity=15, uid=i,
                 is_read=i % 2 == 0, last_seen_at=head.received_at) for i in ids])
        await db.execute(insert(ArchivedFolderMembership), [
            dict(email_id=i, folder="INBOX", last_live_epoch=15, is_read=i % 2 == 0) for i in ids])
        await db.commit()
    await sync()
    assert archive.archive_status["state"] == "ready"
    assert state.snapshot.index.unread["INBOX"] == 152
    async with sessions() as db:
        for model in (EmailMailbox, ArchivedFolderMembership):
            assert dict((await db.execute(select(model.email_id, model.is_read))).all()) == {
                i: i % 2 == 1 for i in ids
            }
