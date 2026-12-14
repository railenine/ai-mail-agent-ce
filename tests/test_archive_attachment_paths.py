from email import policy
from email.message import EmailMessage
from datetime import UTC, datetime
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_engine, init_db
from src.mail import archive
from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder


FILENAME = "report.bin"


class ReadOnlyIMAP:
    folder = MailboxFolder(path="INBOX", delimiter="/", selectable=True)
    uid_validity = 7

    def __init__(self, payloads):
        self.headers = []
        self.originals = {}
        for uid, payload in enumerate(payloads, start=1):
            message = EmailMessage(policy=policy.SMTP)
            message["Message-ID"] = f"<{uid}@example.test>"
            message["From"] = "sender@example.test"
            message["To"] = "recipient@example.test"
            message["Subject"] = f"Report {uid}"
            message.set_content("See attachment.")
            message.add_attachment(
                payload, maintype="application", subtype="octet-stream", filename=FILENAME,
            )
            self.originals[uid] = message.as_bytes()
            self.headers.append(FolderHeader(
                uid=uid, subject=message["Subject"], sender=str(message["From"]),
                received_at=None, unread=True, message_id=message["Message-ID"],
                identifiers=(message["Message-ID"],),
            ))

    async def list_folders(self):
        return [self.folder]

    async def examine_folder(self, folder):
        assert folder == self.folder
        return self.uid_validity, len(self.headers)

    async def all_folder_headers(self, total):
        assert total == len(self.headers)
        return self.headers

    async def fetch_folder_messages_full(self, uids):
        return [(uid, self.originals[uid]) for uid in uids]


@pytest.mark.asyncio
async def test_new_archive_emails_keep_equal_attachment_names_in_separate_directories(
    tmp_path, monkeypatch,
):
    payloads = (b"first\x00report", b"second\xffreport")
    client = ReadOnlyIMAP(payloads)
    storage = tmp_path / "archive"
    monkeypatch.setattr(archive, "archive_status", archive.archive_status.copy())
    # Don't require 2 GiB of free space on the test runner.
    monkeypatch.setattr(
        archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=3 * 1024**3)),
    )

    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await init_db(engine)
        async with sessions() as session:
            await archive.sync_imap_archive(client, session, storage)
        async with sessions() as session:
            emails = {
                email.message_id: email
                for email in (await session.scalars(select(Email))).all()
            }
        assert set(emails) == {header.message_id for header in client.headers}
        for header, expected_payload in zip(client.headers, payloads, strict=True):
            email = emails[header.message_id]
            (attachment,) = email.attachments_metadata
            assert attachment["filename"] == FILENAME
            target = Path(attachment["path"])
            assert target.parent == storage.resolve() / "attachments" / str(email.id)
            assert target.read_bytes() == expected_payload
            assert Path(email.raw_archive_path).read_bytes() == client.originals[header.uid]
        assert not (storage / "attachments" / "None").exists()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_provider_expunges_and_folder_removal_preserve_archive_memberships(tmp_path, monkeypatch):
    client = ReadOnlyIMAP([b"old"])
    folder = client.folder
    header, = client.headers
    monkeypatch.setattr(archive, "archive_status", archive.archive_status.copy())
    monkeypatch.setattr(archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=3 * 1024**3)))
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await init_db(engine)
        async with sessions() as session:
            await archive.sync_imap_archive(client, session, tmp_path)
            original = (await session.scalars(select(Email))).one()
            client.headers = [replace(header, unread=False)]
            await archive.sync_imap_archive(client, session, tmp_path)
            client.headers = []
            await archive.sync_imap_archive(client, session, tmp_path)
            assert (await session.scalars(select(EmailMailbox))).all() == []
            location = await session.get(ArchivedFolderMembership, (original.id, folder.path))
            assert location.is_read is True
            assert Path(original.raw_archive_path).read_bytes() == client.originals[header.uid]
            original.archive_trashed_at = datetime.now(UTC)
            await session.commit()

            # The original reappears in another folder with the same numeric UID.
            client.folder = replace(folder, path="Projects")
            client.headers = [header]
            await archive.sync_imap_archive(client, session, tmp_path)
            await archive.sync_imap_archive(client, session, tmp_path)
            await session.refresh(original)
            assert original.archive_trashed_at is not None
            retained = (await session.scalars(select(ArchivedFolderMembership))).all()
            assert {(m.email_id, m.folder, m.is_read) for m in retained} == {
                (original.id, folder.path, True), (original.id, "Projects", False),
            }
            live = (await session.scalars(select(EmailMailbox))).one()
            assert live.folder == "Projects" and live.email_id == original.id

            # A different MIME original may reuse both the Message-ID and UID
            # within the same folder after the provider resets UIDVALIDITY.
            replacement = ReadOnlyIMAP([b"new"])
            replacement.folder = client.folder
            replacement.uid_validity = client.uid_validity + 1
            await archive.sync_imap_archive(replacement, session, tmp_path)
            live = (await session.scalars(select(EmailMailbox))).one()
            assert live.email_id != original.id and live.uid_validity == replacement.uid_validity
            assert await session.get(ArchivedFolderMembership, (original.id, "Projects"))
            assert await session.get(ArchivedFolderMembership, (live.email_id, "Projects"))
            assert (await session.get(Email, live.email_id)).archive_trashed_at is None

            # Removing the entire folder leaves both prior originals filed there.
            replacement.folder = folder
            replacement.headers = []
            await archive.sync_imap_archive(replacement, session, tmp_path)
            assert (await session.scalars(select(EmailMailbox))).all() == []
            assert len((await session.scalars(select(ArchivedFolderMembership))).all()) == 3
    finally:
        await engine.dispose()
