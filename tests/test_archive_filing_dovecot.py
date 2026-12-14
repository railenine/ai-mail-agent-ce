"""Verify filing from both sides with an independent, disposable TLS mailbox."""

import imaplib
import os

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.db.models import Email
from src.mail.archive import sync_imap_archive
from src.mail.archive_workspace import workspace_archive
from src.mail.imap_client import IMAPClient
from src.main import app
from test_live_attachments_dovecot import disposable_dovecot


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_ARCHIVE_FILING_DOVECOT") != "1", reason="requires disposable TLS Dovecot")
async def test_archive_and_external_filing_keep_the_same_original(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    async def folders(email_id):
        async with sessions() as session:
            return set(await session.scalars(select(ArchivedFolderMembership.folder).where(
                ArchivedFolderMembership.email_id == email_id)))

    async def scan(port, password, *, during_folder_read=None):
        client = IMAPClient("127.0.0.1", port, "synthetic", password)
        if during_folder_read:
            examine = client.examine_folder
            read_headers = client.all_folder_headers
            selected = None

            async def observe_folder(folder, **kwargs):
                nonlocal selected
                selected = folder.path
                return await examine(folder, **kwargs)

            async def observe_read(total):
                rows = await read_headers(total)
                during_folder_read(selected)
                return rows

            client.examine_folder = observe_folder
            client.all_folder_headers = observe_read
        try:
            await client.connect(select_mailbox=False)
            async with sessions() as session:
                await sync_imap_archive(client, session, tmp_path)
        finally:
            await client.disconnect()

    def server_uids(mail, folder):
        assert mail.select(folder)[0] == "OK"
        status, found = mail.uid("SEARCH", None, "ALL")
        assert status == "OK"
        return found[0].split()

    await init_db(engine)
    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        async with disposable_dovecot(tmp_path) as (port, password, cert, tls):
            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            for name, value in {
                "imap_enabled": True, "imap_move_enabled": True, "imap_host": "127.0.0.1",
                "imap_user": "synthetic", "imap_password": password, "imap_port": port,
                "mail_sync_on_start": True, "mail_storage_path": str(tmp_path), "app_auth_enabled": False,
            }.items():
                monkeypatch.setattr(settings, name, value)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                         headers={"Sec-Fetch-Site": "same-origin"}) as http:
                with imaplib.IMAP4_SSL("127.0.0.1", port, ssl_context=tls, timeout=5) as mail:
                    assert mail.login("synthetic", password)[0] == "OK"
                    for folder in ("Projects", "Filed", "Trash"):
                        assert mail.create(folder)[0] == "OK"
                    raw = b"From: fixture@example.test\r\nMessage-ID: <filing@example.test>\r\nSubject: Filing\r\n\r\nFixture\r\n"
                    assert mail.append("INBOX", None, None, raw)[0] == "OK"
                    await scan(port, password)
                    async with sessions() as db:
                        email_id = (await db.scalars(select(Email.id))).one()
                    assert await folders(email_id) == {"INBOX"}

                    # Fire once between the two folder reads, so one direction
                    # initially looks like a copy and the other like an expunge.
                    for source, target in (("INBOX", "Filed"), ("Filed", "INBOX")):
                        moved = []

                        def external_move(folder):
                            if not moved and folder in (source, target):
                                uid, = server_uids(mail, source)
                                assert mail.uid("MOVE", uid, target)[0] == "OK"
                                moved.append(folder)

                        await scan(port, password, during_folder_read=external_move)
                        assert len(moved) == 1
                        assert await folders(email_id) == {target}

                    async def file(source, target):
                        reply = await http.post(f"/api/workspace/archive/{email_id}/move", json={
                            "source_folder": source, "destination_folder": target,
                        })
                        assert reply.status_code == 200, reply.text

                    await file("INBOX", "Projects")
                    assert not server_uids(mail, "INBOX")
                    assert await folders(email_id) == {"Projects"}
                    # The next card action must see the acknowledged filing without
                    # waiting for another scan or using a stale provider UID.
                    await file("Projects", "INBOX")
                    await file("INBOX", "Projects")
                    uid, = server_uids(mail, "Projects")

                    assert mail.uid("MOVE", uid, "Filed")[0] == "OK"
                    await scan(port, password)
                    assert await folders(email_id) == {"Filed"}
                    uid, = server_uids(mail, "Filed")
                    assert mail.uid("MOVE", uid, "Trash")[0] == "OK"
                    await scan(port, password)
                    assert "Filed" in await folders(email_id)
                    uid, = server_uids(mail, "Trash")
                    assert mail.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
                    assert mail.expunge()[0] == "OK"
                    await scan(port, password)
                    await file("Filed", "Projects")
                    places = await folders(email_id)
                    assert "Projects" in places and "Filed" not in places
                    assert not server_uids(mail, "Projects")
                    local = await http.get(f"/api/workspace/threads/email-{email_id}")
                    assert local.status_code == 200
                    assert local.json()[0]["folder"] == "Projects"
                    assert local.json()[0]["archive_folder_detached"] is True
    finally:
        workspace_archive.invalidate()
        await engine.dispose()
