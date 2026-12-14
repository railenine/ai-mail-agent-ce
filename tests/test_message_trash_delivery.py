"""Verify independent archive and IMAP deletion using the disposable TLS mailbox."""

import imaplib
import os
import ssl
from email import policy
from email.message import EmailMessage

import httpx
import pytest
from sqlalchemy import select

from src.config import settings
from src.db import AsyncSessionLocal, Email, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.main import app
from test_thread_delivery import scan


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_MESSAGE_TRASH") != "1", reason="requires disposable TLS IMAP")
async def test_removing_from_one_source_preserves_the_other_after_sync():
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "trash-smoke"
    await init_db()
    subjects = ["leave-in-archive", "leave-on-imap", "remove-both-1", "remove-both-2", "untouched"]
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        assert mail.create("Trash")[0] == "OK"
        for subject in subjects:
            msg = EmailMessage()
            msg["From"] = "test@example.org"
            msg["To"] = "owner@example.org"
            msg["Subject"] = subject
            msg["Message-ID"] = f"<{subject}@example.org>"
            msg.set_content("Disposable deletion test")
            assert mail.append("INBOX", None, None, msg.as_bytes(policy=policy.SMTP))[0] == "OK"
        await scan()
        async with AsyncSessionLocal() as db:
            ids = dict((await db.execute(select(Email.subject, Email.id))).all())
        assert set(ids) == set(subjects)
        base = "/api/workspace/message-trash"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                                     headers={"Origin": "https://localhost", "Sec-Fetch-Site": "same-origin"}) as client:
            login = await client.post("/login", data={"username": settings.app_auth_username, "next": "/",
                                                      "password": settings.app_auth_password.get_secret_value()})
            assert login.status_code == 303
            for scope, selected in [("imap", subjects[:1]), ("archive", subjects[1:2]), ("both", subjects[2:4])]:
                preview = await client.post(base+"/preview", json={"messages": [{"archive_id": ids[s]} for s in selected]})
                assert preview.status_code == 200, preview.text
                data = preview.json()
                assert data["archive_count"] == data["imap_count"] == len(selected), data
                items = [{"token": item["token"], "archive": scope != "imap", "imap": scope != "archive"}
                         for item in data["items"]]
                result = await client.post(base+"/apply", json={"scope": scope, "items": items})
                assert result.status_code == 200, result.text
                results = result.json()["results"]
                assert len(results) == len(selected)
                for row in results:
                    for part in ("archive", "imap"):
                        assert row[part] == ("done" if scope in (part, "both") else "skipped"), row
            # Repeated full scans must preserve the independent decisions.
            await scan()
            await scan()
            for mailbox, expected in (("INBOX", {subjects[1], subjects[4]}), ("Trash", {subjects[0], *subjects[2:4]})):
                assert mail.select(mailbox, readonly=True)[0] == "OK"
                for subject in subjects:
                    status, rows = mail.uid("search", None, "HEADER", "Message-ID", f'"<{subject}@example.org>"')
                    assert status == "OK" and len(rows[0].split()) == int(subject in expected), (mailbox, subject)
            async with AsyncSessionLocal() as db:
                for i, subject in enumerate(subjects):
                    email_id = ids[subject]
                    email = await db.get(Email, email_id)
                    assert (email.archive_trashed_at is not None) == (i in (1, 2, 3))
                    assert await db.get(ArchivedFolderMembership, (email_id, "INBOX"))
            restored = await client.post("/api/emails/archive-restore", json={"email_ids": [ids[subjects[2]]]})
            assert restored.status_code == 200 and restored.json()["updated"] == 1
            assert mail.select("INBOX", readonly=True)[1] == [b"2"]
            # Archive purge must not move, flag, or expunge the surviving IMAP copy.
            def server_state():
                assert mail.select("INBOX", readonly=True)[0] == "OK"
                status, result = mail.uid("search", None, "ALL")
                assert status == "OK"
                return [(uid, mail.uid("fetch", uid, "(FLAGS BODY.PEEK[])")) for uid in result[0].split()]

            before = server_state()
            trash = "/api/workspace/archive/trash"
            row, = [r for r in (await client.get(trash)).json()["emails"] if r["id"] == ids[subjects[1]]]
            body = {"items": [{"id": row["id"], "trashed_at": row["trashed_at"]}]}
            response = await client.post(trash + "/purge", json=body)
            assert response.status_code == 200 and response.json() == {"deleted": 1}
            await scan()
            await scan()
            assert server_state() == before and len(before) == 2
            assert (await client.get(f"{trash}/{row['id']}")).status_code == 404
            async with AsyncSessionLocal() as db:
                assert set(await db.scalars(select(Email.subject))) == set(subjects) - {subjects[1]}
