"""Opt-in only, with the isolated Dovecot account in smoke_thread_delivery.py."""
import imaplib
import os
import ssl
from pathlib import Path

import pytest
from sqlalchemy import select

from src.config import settings
from src.db import AsyncSessionLocal, Email, EmailMailbox, init_db
from src.mail.archive import archive_status, sync_imap_archive
from src.mail.archive_workspace import workspace_archive
from src.mail.imap_client import IMAPClient


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_ARCHIVE_DELTA") != "1", reason="requires disposable TLS Dovecot")
async def test_resync_after_restart():
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "delta-smoke"
    await init_db()
    root = Path(settings.mail_storage_path)
    commands = []

    async def scan(*, enabled=True):
        # No client cache survives. The checkpoint must work across logins.
        client = IMAPClient("127.0.0.1", 993, settings.imap_user, settings.imap_password)
        commands.clear()
        workspace_archive.invalidate()
        try:
            await client.connect(select_mailbox=False)
            if enabled:
                await client.enable_archive_changes()
                assert client.archive_resync == "qresync"
            send = client.client.protocol.send

            def observe(line, *args, **kwargs):
                if "FETCH" in line:
                    commands.append(line)
                return send(line, *args, **kwargs)

            client.client.protocol.send = observe
            async with AsyncSessionLocal() as db:
                await sync_imap_archive(client, db, root)
                assert archive_status["state"] == "ready"
                return {(uid, path, seen) for uid, path, seen in await db.execute(
                    select(EmailMailbox.uid, EmailMailbox.folder, EmailMailbox.is_read)
                )}
        finally:
            await client.disconnect()

    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=6) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        assert mail.create("Filed")[0] == "OK"

        def append(key):
            raw = (f"From: fixture@example.test\r\nSubject: Order {key}\r\n"
                   f"Message-ID: <{key}@example.test>\r\n\r\nSynthetic letter\r\n").encode()
            assert mail.append("INBOX", None, None, raw)[0] == "OK"

        append("one")
        append("two")
        expected = {(1, "INBOX", False), (2, "INBOX", False)}
        assert await scan() == expected
        assert commands
        assert await scan() == expected
        assert not commands
        assert mail.select("INBOX")[0] == "OK"
        assert mail.uid("STORE", "1", "+FLAGS.SILENT", r"(\Seen)")[0] == "OK"
        expected = {(1, "INBOX", True), (2, "INBOX", False)}
        assert await scan() == expected
        assert len(commands) == 1 and "CHANGEDSINCE" in commands[0] and "VANISHED" in commands[0]
        append("three")
        expected.add((3, "INBOX", False))
        assert await scan() == expected
        assert any("CHANGEDSINCE" in cmd for cmd in commands)
        assert mail.uid("MOVE", "2", "Filed")[0] == "OK"
        expected = {(1, "INBOX", True), (3, "INBOX", False), (1, "Filed", False)}
        assert await scan() == expected
        assert any("CHANGEDSINCE" in cmd for cmd in commands)
        assert mail.uid("STORE", "3", "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
        assert mail.expunge()[0] == "OK"
        expected.remove((3, "INBOX", False))
        assert await scan() == expected
        assert len(commands) == 1 and "CHANGEDSINCE" in commands[0]
        async with AsyncSessionLocal() as db:
            assert len((await db.scalars(select(Email.id))).all()) == 3
        assert await scan(enabled=False) == expected
        assert commands and not any("CHANGEDSINCE" in cmd for cmd in commands)
