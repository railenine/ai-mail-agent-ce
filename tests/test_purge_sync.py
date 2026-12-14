"""Purging the archive must not re-import a surviving IMAP message."""

from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import Email, Thread
from src.db.archive_models import ArchiveExclusion, ExcludedMailbox
from src.mail import monitor
from src.mail.imap_client import IMAPClient
from src.mail.message_marks import account_key
from test_archive_first_workspace import panel  # noqa: F401


@pytest.mark.asyncio
async def test_excluded_original_skipped_across_move_flag_change_and_uid_reset(panel, tmp_path, monkeypatch):
    mail, sync, state, _, _, engine = panel
    sessions = async_sessionmaker(engine)
    removed = mail.add("INBOX", 1, "removed", 1)
    key = "sha256:" + sha256(removed).hexdigest()
    async with sessions() as db:
        db.add(ArchiveExclusion(account=account_key(), key=key))
        await db.commit()
    await sync()
    assert not list(tmp_path.rglob("*.eml"))
    assert state.snapshot.index is not None and not state.snapshot.index.locations
    assert state.snapshot.coverage["INBOX"].unread == 1
    header, _ = mail.messages["INBOX"][1]
    with monkeypatch.context() as m:
        fetch = AsyncMock(side_effect=AssertionError("Fetched known excluded UID"))
        m.setattr(mail, "fetch_folder_messages_full", fetch)
        mail.messages["INBOX"][1] = replace(header, unread=False), removed
        await sync()
        fetch.assert_not_awaited()
    assert state.snapshot.coverage["INBOX"].unread == 0
    async with sessions() as db:
        assert (await db.scalars(select(ExcludedMailbox))).one().is_read

    mail.messages["INBOX"].clear()
    mail.messages["Filed"][9] = replace(header, uid=9), removed
    await sync()
    async with sessions() as db:
        only = (await db.scalars(select(ExcludedMailbox))).one()
        assert (only.folder, only.uid, only.uid_validity) == ("Filed", 9, 15)
        assert not await db.scalar(select(Email.id))
    assert not list(tmp_path.rglob("*.eml"))

    # A new epoch permits reuse of the UID. A different MIME with the
    # same Message-ID must not be discarded along with the original.
    mail.epochs["Filed"] += 1
    replacement = mail.add("Filed", 9, "replacement", 2, own_name="removed")
    await sync()
    assert state.snapshot.index is not None and len(state.snapshot.index.locations) == 1
    async with sessions() as db:
        assert (await db.scalars(select(Email.subject))).one() == "Synthetic replacement"
        assert not (await db.scalars(select(ExcludedMailbox))).all()
    assert [path.read_bytes() for path in tmp_path.rglob("*.eml")] == [replacement]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_id", [False, True])
async def test_idle_uses_exact_mime_for_exclusion_and_accepts_new_mail(panel, monkeypatch, with_id):
    _, _, _, _, _, engine = panel
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(monitor, "AsyncSessionLocal", sessions)
    imap = IMAPClient("fixture.invalid", 993, "fixture", "")
    worker = monitor.EmailMonitor(imap)
    original = ((b"Message-ID: <reused@example.test>\r\n" if with_id else b"") +
                b"From: sender@example.test\r\nSubject: Topic\r\n\r\nremoved")
    async with sessions() as db:
        db.add(ArchiveExclusion(account=account_key(), key="sha256:" + sha256(original).hexdigest()))
        await db.commit()

    async def idle(raw):
        imap.client = SimpleNamespace(fetch=AsyncMock(return_value=SimpleNamespace(
            result="OK", lines=[b"1 FETCH", bytearray(raw)])))
        await worker._process_message(await imap.fetch_message("1"))

    await idle(original)
    async with sessions() as db:
        assert not await db.scalar(select(Email.id))
        assert not await db.scalar(select(Thread.id))
    replacement = original.replace(b"removed", b"new")
    await idle(replacement)
    await idle(replacement)
    async with sessions() as db:
        message = (await db.scalars(select(Email))).one()
        assert message.body_text == "new"
        assert message.message_id == ("<reused@example.test>" if with_id else "sha256:" + sha256(replacement).hexdigest())
