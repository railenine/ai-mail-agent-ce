"""Verify independent archive and IMAP Inbox counts using a disposable Dovecot."""
import imaplib
import os
import ssl
from email import policy
from email.message import EmailMessage

import httpx
import pytest
from sqlalchemy import select

from src.config import settings
from src.db import ArchivedFolderMembership, AsyncSessionLocal, Email, init_db
from src.main import app
from test_thread_delivery import scan


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_INBOX_COUNTS") != "1", reason="requires disposable TLS IMAP")
async def test_retained_unread_and_live_unread_can_be_opened_independently():
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "unread-smoke"
    await init_db()
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        originals = ["<retained@example.test>", "<live@example.test>"]
        for identity in originals:
            msg = EmailMessage()
            msg["Message-ID"] = identity
            msg["Subject"] = identity.strip("<>")
            msg["From"] = "sender@example.test"
            msg["To"] = "owner@example.test"
            msg.set_content("Disposable unread fixture")
            assert mail.append("INBOX", None, None, msg.as_bytes(policy=policy.SMTP))[0] == "OK"
        await scan()
        assert mail.select("INBOX")[0] == "OK"
        status, data = mail.uid("search", None, "HEADER", "Message-ID", '"<retained@example.test>"')
        assert status == "OK" and len(data[0].split()) == 1
        assert mail.uid("store", data[0], "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
        assert mail.expunge()[0] == "OK"
        await scan()
        async with AsyncSessionLocal() as db:
            ids = dict((await db.execute(select(Email.message_id, Email.id))).all())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://localhost",
            headers={"Origin": "https://localhost", "Sec-Fetch-Site": "same-origin"},
        ) as client:
            login = await client.post("/login", data={
                "username": settings.app_auth_username,
                "password": settings.app_auth_password.get_secret_value(), "next": "/",
            })
            assert login.status_code == 303

            async def check(archive, server):
                reply = await client.get("/api/workspace/folders", params={"archive_first": "true", "unread": "full"})
                reply.raise_for_status()
                inbox = next(row for row in reply.json()["folders"] if row["path"] == "INBOX")
                assert (inbox["unread_count"], inbox["imap_unread_count"]) == (archive, server)
                for source, expected_count in [("archive_first", archive), ("live_only", server)]:
                    page = await client.get("/api/workspace/folders/threads", params={
                        "path": "INBOX", source: "true", "unread_only": "true",
                    })
                    page.raise_for_status()
                    threads = page.json()["threads"]
                    assert len(threads) == expected_count
                    assert all(thread["unread"] for thread in threads)
                # Observe flags saved by the panel's separate IMAP session.
                assert mail.select("INBOX", readonly=True)[0] == "OK"
                status, unseen = mail.uid("search", None, "UNSEEN")
                assert status == "OK" and len(unseen[0].split()) == server

            await check(2, 1)
            for identity, expected, remaining in [(originals[0], "archive_only", 1), (originals[1], "synced", 0)]:
                reply = await client.post("/api/workspace/message-read", json={"archive_id": ids[identity], "folder": "INBOX"})
                assert reply.json() == {"is_read": True, "imap": expected}
                await check(remaining, remaining)
            await scan()
            await check(0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["archive", "imap"])
@pytest.mark.skipif(os.getenv("TEST_INBOX_COUNTS") != "1", reason="requires disposable TLS IMAP")
async def test_bulk_read_respects_folder_copies_and_late_mail(source):
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "unread-smoke"
    await init_db()
    folder, peer = "Work-" + source, "Other-" + source
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        for path in (folder, peer):
            assert mail.create(path)[0] == "OK"

        def append(path, key):
            message = EmailMessage()
            message["Message-ID"] = f"<bulk-{source}-{key}@example.test>"
            message["Subject"] = key
            message["From"] = "sender@example.test"
            message["To"] = "owner@example.test"
            message.set_content("Disposable folder-read fixture.")
            assert mail.append(path, None, None, message.as_bytes(policy=policy.SMTP))[0] == "OK"

        def uid_of(key):
            mid = f'"<bulk-{source}-{key}@example.test>"'
            status, data = mail.uid("search", None, "HEADER", "Message-ID", mid)
            assert status == "OK" and len(data[0].split()) == 1
            return data[0]

        def seen(path, key):
            assert mail.select(path, readonly=True)[0] == "OK"
            status, data = mail.uid("fetch", uid_of(key), "(FLAGS)")
            assert status == "OK" and len(data) == 1 and b"FLAGS" in data[0]
            return br"\Seen" in imaplib.ParseFlags(data[0])

        for key in ("shared", "ordinary", "retained"):
            append(folder, key)
        append(peer, "shared")
        await scan()
        assert mail.select(folder)[0] == "OK"
        assert mail.uid("store", uid_of("retained"), "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
        assert mail.expunge()[0] == "OK"
        await scan()
        scope = {"source":source, "path":folder}
        url = "/api/workspace/folder-read/"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                                     headers={"Sec-Fetch-Site":"same-origin"}) as client:
            login = await client.post("/login", data={"username":settings.app_auth_username,
                "password":settings.app_auth_password.get_secret_value(), "next":"/"})
            assert login.status_code == 303
            preview = await client.post(url+"preview", json=scope)
            assert preview.is_success, preview.text
            count = 3 if source == "archive" else 2
            assert preview.json()["count"] == count
            append(folder, "late")
            await scan()
            applied = await client.post(url+"apply", json={**scope, "token":preview.json()["token"]})
            assert applied.is_success, applied.text
            assert applied.json() == {"count":count, "pending":0}
            assert seen(folder, "shared") and seen(folder, "ordinary")
            assert not seen(folder, "late") and not seen(peer, "shared")
            await scan()
            remaining = await client.post(url+"preview", json=scope)
            assert remaining.json()["count"] == 1
            async with AsyncSessionLocal() as db:
                stmt = select(Email.message_id, ArchivedFolderMembership.folder, ArchivedFolderMembership.is_read
                              ).join(ArchivedFolderMembership).where(ArchivedFolderMembership.folder.in_([folder, peer]))
                flags = {(mid, path):is_read for mid, path, is_read in await db.execute(stmt)}
                def archived(path, key):
                    return flags[f"<bulk-{source}-{key}@example.test>", path]
                assert archived(folder, "retained") == (source == "archive")
                assert archived(folder, "shared") and archived(folder, "ordinary")
                assert not archived(folder, "late") and not archived(peer, "shared")
