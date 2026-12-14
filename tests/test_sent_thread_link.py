from datetime import datetime, UTC

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ArchivedFolderMembership, ComposeDraft, Email, get_engine, init_db
from src.mail.archive_workspace import load_index
from src.mail.folders import MailboxFolder


@pytest.mark.asyncio
async def test_confirmed_sent_receipt_connects_reply_to_source_without_message_id(tmp_path):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            src = Email(message_id="sha256:source", subject="Original", sender="source@example.org")
            copy = Email(message_id="<sent@example.org>", subject="Edited", sender="owner@example.org")
            other = Email(message_id="<other@example.org>", subject="Unrelated", sender="other@example.org")
            db.add_all([src, copy, other])
            await db.flush()
            for mail, folder in [(src,"INBOX"),(copy,"Sent"),(other,"INBOX")]:
                db.add(ArchivedFolderMembership(email_id=mail.id, folder=folder))
            receipt = ComposeDraft(id="test-receipt", owner="owner", lookup_key="fixture",
                                   source={"archive_id":src.id}, source_archive_id=src.id,
                                   mode="reply", status="sent", version=3, to=[], cc=[], bcc=[], subject=copy.subject,
                                   body="", attachments=[], attachment_ids=[], updated_at=datetime.now(UTC),
                                   message_id=copy.message_id, sent_folder="Sent")
            db.add(receipt)
            await db.commit()
            folders = [MailboxFolder(folder, "/", True) for folder in ("INBOX","Sent")]
            async def members():
                index = await load_index(db, folders, None, {src.id:(None,None)}, tmp_path, b"test")
                return set(index.groups[False][src.id])
            assert await members() == {src.id,copy.id}
            receipt.status = "unknown"
            await db.commit()
            assert await members() == {src.id}
            receipt.status, receipt.sent_folder = "sent", "Elsewhere"
            await db.commit()
            assert await members() == {src.id}
    finally:
        await engine.dispose()
