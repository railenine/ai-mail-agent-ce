"""Filing retries, cursor identity and fairness, including an archive above the UI index limit."""
import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.api import archive_move
from src.config import settings
from src.db import Email
from src.db.archive_models import EmailMailbox, ImapFilingConfig, ImapFilingCursor, ImapFilingReceipt
from src.mail import filing_worker as worker
from src.mail.archive_workspace import ArchiveSnapshot, FolderCoverage, account, workspace_archive
from src.mail.folders import MailboxFolder
from src.mail.message_marks import account_key
from test_folder_threading import panel  # noqa: F401


@pytest.mark.asyncio
async def test_disconnect_after_acknowledged_move_cannot_be_a_transport_retry(monkeypatch):
    async def close_failed(link, digest, change, epoch, observed, automatic):
        observed["row"] = object()  # The server already returned COPYUID.
        raise HTTPException(503, detail={"code":"move_store_unavailable"})
    monkeypatch.setattr(archive_move, "_verified_move", close_failed)
    with pytest.raises(HTTPException) as result:
        await archive_move.move_live_copy(None, "", None, 1, automatic=True)
    assert result.value.detail["code"] == "outcome_unknown"


async def seed(db, states, subjects, *, destination_epoch=10):
    scope = account_key()
    rule = {"name":"tickets","enabled":True,"destination":"Target","match":"all","filters":[
        {"field":"subject","operator":"contains","value":"ticket"}]}
    db.add(ImapFilingConfig(account=scope, revision=1, rules=[rule], destination_epochs={"Target":destination_epoch}))
    for i, (folder, uid, subject) in enumerate(subjects,1):
        db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="sender@example.test", subject=subject,
                     raw_archive_path=f"/synthetic/{i}.eml"))
        await db.flush()
        db.add(EmailMailbox(folder=folder, uid_validity=states[folder], uid=uid, email_id=i, last_seen_at=datetime.now(UTC)))
    await db.commit()
    workspace_archive.snapshot = ArchiveSnapshot(
        account(db,settings.mail_storage_path), tuple(MailboxFolder(path,"/",True) for path in states), True,
        {path:FolderCoverage(epoch,0,0,b"") for path, epoch in states.items()}, datetime.now(UTC), None,
    )


@pytest.mark.asyncio
async def test_transient_then_unknown_never_automoves_returned_original(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setitem(worker.archive_status, "state", "ready")
    move = AsyncMock(side_effect=[HTTPException(503,detail={"code":"imap_unavailable"}),
                                  HTTPException(409,detail={"code":"outcome_unknown"})])
    monkeypatch.setattr(worker,"move_membership",move)
    async with sessions() as db:
        await seed(db,{"INBOX":8,"Target":10},[("INBOX",1,"not matched"),("INBOX",2,"a ticket")])
        # A previous (retired) namespace used much larger UIDs. Retry in the new epoch must start from zero.
        key = (account_key(),"INBOX")
        db.add(ImapFilingCursor(account=key[0],source_folder=key[1],revision=1,uid_validity=7,last_uid=2048))
        await db.commit()
        assert not await worker.run_filing_batch(db)
        cursor = await db.get(ImapFilingCursor,key)
        assert (cursor.uid_validity,cursor.last_uid) == (8,1)
        assert await db.get(ImapFilingReceipt,(key[0],2)) is None
        assert await worker.run_filing_batch(db)
        assert (await db.get(ImapFilingReceipt,(key[0],2))).revision == 1
        assert cursor.last_uid == 2
        # The same archived bytes now have a new live UID. Never issue another write after uncertain MOVE.
        link = await db.scalar(select(EmailMailbox).where(EmailMailbox.email_id == 2))
        link.uid = 52
        await db.commit()
        assert await worker.run_filing_batch(db)
        assert cursor.last_uid == 52
        assert not await worker.run_filing_batch(db)
        assert move.await_count == 2


@pytest.mark.asyncio
async def test_large_backlog_fairness_and_recreated_destination(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(settings,"imap_move_enabled",True)
    monkeypatch.setitem(worker.archive_status,"state","ready")
    move = AsyncMock()
    monkeypatch.setattr(worker,"move_membership",move)
    async with sessions() as db:
        bulk = [("Alpha",uid,"ordinary") for uid in range(1,worker.BATCH_SIZE*2+2)]
        bulk += [("Beta",1,"ticket"),("Sent",1,"ticket")]
        await seed(db,{"Alpha":8,"Beta":9,"Target":11,"Sent":13},bulk)
        assert await worker.run_filing_batch(db)
        first = await db.get(ImapFilingCursor,(account_key(),"Alpha"))
        assert first.last_uid == worker.BATCH_SIZE
        assert await worker.run_filing_batch(db)
        current = await db.get(ImapFilingConfig,account_key())
        assert (current.next_after_folder,current.last_error,current.last_error_uid) == ("Beta","destination_epoch_changed",1)
        assert await db.get(ImapFilingCursor,(account_key(),"Sent")) is None
        assert await worker.run_filing_batch(db)
        assert await worker.run_filing_batch(db)
        assert not await worker.run_filing_batch(db)
        assert first.last_uid == worker.BATCH_SIZE*2+1
        move.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_after_remote_move_before_local_commit(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setitem(worker.archive_status, "state", "ready")
    transfer = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(worker, "move_membership", transfer)
    key = account_key()
    async with sessions() as db:
        await seed(db, {"INBOX":8,"Target":10}, [("INBOX",1,"ticket")])
        with pytest.raises(asyncio.CancelledError):
            await worker.run_filing_batch(db)
    async with sessions() as db:
        receipt = await db.get(ImapFilingReceipt, (key,1))
        assert (receipt.state, receipt.source_folder, receipt.source_uid) == ("reserved","INBOX",1)
        # MOVE succeeded, but its process died. The owner returns the message before the new worker starts.
        original = await db.scalar(select(EmailMailbox).where(EmailMailbox.email_id == 1))
        original.uid = 99
        await db.commit()
        assert await worker.run_filing_batch(db)
        assert not await worker.run_filing_batch(db)
        config = await db.get(ImapFilingConfig, key)
        assert (config.last_error,config.last_error_folder,config.last_error_uid) == ("outcome_unknown","INBOX",1)
        assert receipt.state == "uncertain"
        # An editor may change unrelated rules. This unknown write still cannot be blindly repeated.
        config.revision += 1
        await db.commit()
        assert await worker.run_filing_batch(db)
        assert not await worker.run_filing_batch(db)
    transfer.assert_awaited_once()


@pytest.mark.asyncio
async def test_definitive_message_refusal_does_not_block_next_uid(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setitem(worker.archive_status,"state","ready")
    attempts = []
    async def transfer(db, email_id, change, **options):
        attempts.append(email_id)
        if email_id == 1:
            raise HTTPException(409, detail={"code":"move_refused"})
        link = await db.scalar(select(EmailMailbox).where(EmailMailbox.email_id == email_id))
        link.folder, link.uid_validity, link.uid = change.destination_folder, options["expected_destination_epoch"], 1
        await db.commit()
    monkeypatch.setattr(worker, "move_membership", transfer)
    async with sessions() as db:
        await seed(db, {"INBOX":8,"Target":10}, [("INBOX",1,"ticket A"),("INBOX",2,"ticket B")])
        for _ in range(5):
            if not await worker.run_filing_batch(db):
                break
        assert attempts == [1,2]
        assert (await db.get(ImapFilingConfig,account_key())).last_error == "move_refused"
        assert await db.get(ImapFilingReceipt,(account_key(),1)) is None
        assert (await db.get(ImapFilingReceipt,(account_key(),2))).state == "confirmed"
