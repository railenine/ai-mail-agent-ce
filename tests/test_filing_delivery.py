"""End-to-end physical filtering on the disposable TLS Dovecot used by panel CI."""
import asyncio
import imaplib
import os
import ssl
from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from src.api.filing_filters import FilingRule
from src.config import settings
from src.db import AsyncSessionLocal, Email, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.mail import archive, smart_filing
from src.mail.archive_workspace import workspace_archive
from src.mail.filing_worker import filing_worker
from src.mail.imap_client import IMAPClient
from src.main import app
from test_thread_delivery import scan


def original(key, subject):
    message = EmailMessage()
    message["Message-ID"] = f"<{key}@filing.example.test>"
    message["From"] = "Logistics <dispatch@example.test>"
    message["To"] = "Owner <owner@example.test>"
    message["Subject"] = subject
    message.set_content("Disposable filter fixture")
    return message.as_bytes(policy=policy.SMTP)


@asynccontextmanager
async def background():
    ready, wakeup = asyncio.Event(), asyncio.Event()
    client = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
    jobs = [asyncio.create_task(archive.archive_worker(client, settings.mail_storage_path, wakeup, filing_ready=ready)),
            asyncio.create_task(filing_worker(ready))]
    try:
        yield wakeup
    finally:
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_IMAP_FILING") != "1", reason="requires disposable TLS IMAP")
async def test_rules_file_old_and_new_mail_and_respect_external_return(monkeypatch):
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "filing-smoke"
    await init_db()
    monkeypatch.setattr(archive, "_MIN_SCAN_PAUSE", .1)
    monkeypatch.setattr(archive, "_SCAN_INTERVAL", 1.0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://localhost",
                                 headers={"Origin":"https://localhost","Sec-Fetch-Site":"same-origin"}) as panel:
        login = await panel.post("/login",data={"username":settings.app_auth_username,"next":"/",
                                               "password":settings.app_auth_password.get_secret_value()})
        assert login.status_code == 303
        url = "/api/workspace/filing-filters"
        def rule(name, term, destination):
            return {"name": name, "destination": destination, "enabled":True, "match":"all",
                    "filters":[{"field":"subject","operator":"contains","value":term}]}

        with imaplib.IMAP4_SSL("127.0.0.1",993,ssl_context=ssl.create_default_context(), timeout=6) as mail:
            mail.login(settings.imap_user, settings.imap_password)
            for path in ["Submissions","Orders","Quotes","Revised","Sent"]:
                assert mail.create(path)[0] == "OK"
            def append(folder,key,subject):
                assert mail.append(folder,None,None,original(key,subject))[0] == "OK"

            def uids(folder, key):
                assert mail.select(folder, readonly=True)[0] == "OK"
                ok, rows = mail.uid("search",None,"HEADER","Message-ID",f'"<{key}@filing.example.test>"')
                assert ok == "OK"
                return rows[0].split()

            async def expect(key, folders):
                for _ in range(120):
                    async with AsyncSessionLocal() as db:
                        local = set(await db.scalars(select(ArchivedFolderMembership.folder).join(Email)
                            .where(Email.message_id == f"<{key}@filing.example.test>")))
                    if local == folders and all(len(uids(folder,key)) == 1 for folder in folders):
                        return
                    await asyncio.sleep(.2)
                pytest.fail(f"{key}: expected archive/live folders {folders}, last archive folders {local}")

            append("INBOX","one","Order 47 quote")
            append("Submissions","two","Order 47 ETA")
            append("INBOX","stay","Personal note")
            append("Sent","protected","Order 47 from Sent")
            append("Submissions","duplicate","Order 47 copied")
            append("Orders","duplicate","Order 47 copied")
            rules = [rule("Orders","Order 47","Orders"),rule("Quotes","quote","Quotes")]
            await scan()
            suggest = AsyncMock(return_value=[(FilingRule.model_validate(r), "Synthetic suggestion") for r in rules])
            monkeypatch.setattr(smart_filing, "suggest_rules", suggest)
            smart = "/api/workspace/smart-filing/"
            proposed = await panel.post(smart + "propose", json={"path":"INBOX"})
            assert proposed.status_code == 200, proposed.text
            preview = proposed.json()
            assert { (m["subject"], m["source"], m["destination"]) for m in preview["messages"] } == {
                ("Order 47 quote", "INBOX", "Orders"), ("Order 47 ETA", "Submissions", "Orders"),
            }
            assert len(preview["messages"]) == 2 and preview["token"]
            assert (await panel.get(url)).json()["rules"] == []
            assert uids("INBOX","one") and not uids("Orders","one")
            assert uids("Submissions","two") and not uids("Orders","two")
            confirmed = await panel.post(smart + "confirm", json={"path":"INBOX", "token":preview["token"],
                                         "rules":[entry["rule"] for entry in preview["rules"]]})
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["queued"] == 2 and confirmed.json()["saved"] == 2
            revision = confirmed.json()["revision"]
            suggest.assert_awaited_once()
            async with background() as wake:
                wake.set()
                await expect("one",{"Orders"})
                await expect("two",{"Orders"})
                await expect("stay",{"INBOX"})
                await expect("protected",{"Sent"})
                await expect("duplicate",{"Submissions","Orders"})
                assert not uids("Quotes","one") and not uids("INBOX","one") and not uids("Submissions","two")

            # A second client files a message by COPY and a later EXPUNGE. Let a
            # complete scan see both UIDs before removing the source UID.
            raw = original("split-copy", "Order 47 product tasks")
            assert mail.append("INBOX", None, None, raw)[0] == "OK"
            append("INBOX", "expunged", "Order 47 without a destination copy")
            source_uid, = uids("INBOX", "split-copy")
            ordinary_uid, = uids("INBOX", "expunged")
            assert mail.select("INBOX")[0] == "OK"
            assert mail.uid("COPY", source_uid, "Orders")[0] == "OK"
            target_uid, = uids("Orders", "split-copy")
            await scan()
            await expect("split-copy", {"INBOX", "Orders"})
            await expect("expunged", {"INBOX"})

            async def archive_rows(key):
                async with AsyncSessionLocal() as db:
                    return (await db.execute(select(
                        Email.id, Email.raw_archive_path, ArchivedFolderMembership.folder,
                    ).join(ArchivedFolderMembership, ArchivedFolderMembership.email_id == Email.id)
                      .where(Email.message_id == f"<{key}@filing.example.test>"))).all()

            source, = [r for r in await archive_rows("split-copy") if r.folder == "INBOX"]
            retained, = await archive_rows("expunged")
            assert mail.select("INBOX")[0] == "OK"
            assert mail.uid("STORE", b",".join([source_uid, ordinary_uid]), "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
            assert mail.expunge()[0] == "OK"
            for _ in range(2):
                await scan()
                assert await archive_rows("split-copy") == [(source.id, source.raw_archive_path, "Orders")]
                assert await archive_rows("expunged") == [retained]
                assert uids("Orders", "split-copy") == [target_uid]
                assert not uids("INBOX", "split-copy") and not uids("INBOX", "expunged")
            assert Path(source.raw_archive_path).read_bytes() == raw
            assert Path(retained.raw_archive_path).is_file()

            # Restart the consumers, with the owner having returned the already filed original.
            uid, = uids("Orders","one")
            assert mail.select("Orders")[0] == "OK"
            assert mail.uid("MOVE",uid,"INBOX")[0] == "OK"
            append("Submissions","new","a new quote")
            workspace_archive.invalidate()
            async with background() as wake:
                await expect("new",{"Quotes"})
                await expect("one",{"INBOX"})
                same = await panel.put(url,json={"revision":revision,"rules":rules})
                assert same.status_code == 200 and same.json()["revision"] == revision, same.text
                assert not uids("Orders","one")
                change = await panel.put(url,json={"revision":revision,"rules":[rule("Revised","Order 47","Revised")]})
                assert change.status_code == 200 and change.json()["revision"] > revision, change.text
                wake.set()
                await expect("one",{"Revised"})
                await expect("two",{"Revised"})
                await expect("protected",{"Sent"})
                assert not uids("INBOX","one") and not uids("Orders","two")
