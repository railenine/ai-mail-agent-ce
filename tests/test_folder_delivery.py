"""Verify physical folders, filing and folder-scoped rules on a disposable TLS mailbox."""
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
from src.mail.folders import parse_folders
from src.main import app
from test_thread_delivery import scan


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_PANEL_FOLDERS") != "1", reason="requires disposable TLS IMAP")
async def test_nested_folders_rules_and_moves():
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "folder-smoke"
    await init_db()
    base = "/api/workspace"
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)

        def append(key, subject, folder="INBOX"):
            message = EmailMessage()
            message["Message-ID"] = f"<{key}@example.org>"
            message["From"] = f"{key}@example.org"
            message["To"] = "owner@example.org"
            message["Subject"] = subject
            message.set_content("Disposable fixture")
            assert mail.append(folder, None, None, message.as_bytes(policy=policy.SMTP))[0] == "OK"

        append("quote", "Freight 47 quote")
        append("eta", "Freight 47 ETA")
        append("other", "Miscellaneous")
        await scan()
        async with AsyncSessionLocal() as db:
            ids = dict((await db.execute(select(Email.message_id, Email.id))).all())
        quote, eta, other = (ids[f"<{k}@example.org>"] for k in ("quote","eta","other"))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://localhost",
                                     headers={"Origin":"https://localhost","Sec-Fetch-Site":"same-origin"}) as client:
            resp = await client.post("/login", data={"username":settings.app_auth_username, "next":"/",
                                                     "password":settings.app_auth_password.get_secret_value()})
            assert resp.status_code == 303
            async def create(source, name, parent=None):
                result = await client.post(base+"/physical-folders", json={"source":source,"name":name,"parent":parent})
                assert result.is_success, result.text
                return result.json()["path"]

            local = await create("archive", "Личный архив")
            local_child = await create("archive", "Партии", local)
            remote = await create("imap", "Проекты & закупки")
            remote_child = await create("imap", "Партии", remote)
            status, raw = mail.list()
            assert status == "OK"
            boxes = {f.path:f for f in parse_folders(raw)}
            assert remote in boxes and remote_child in boxes
            assert local not in boxes and local_child not in boxes
            await scan()
            archive = await client.get(base+"/physical-folders", params={"source":"archive"})
            assert archive.status_code == 200 and local_child in {f["path"] for f in archive.json()["folders"]}

            def rule(name, term):
                return {"name":name, "match":"all", "filters":[{"field":"subject","operator":"contains","value":term}]}
            config = {"mode":"rules","rules":[rule("Груз 47","Freight 47"),rule("Сроки","ETA")]}
            target = {"path":"INBOX"}
            current = await client.get(base+"/folder-threading", params=target)
            assert current.status_code == 200, current.text
            config["revision"] = current.json()["revision"]
            preview = await client.post(base+"/folder-threading/preview", params=target, json=config)
            assert preview.status_code == 200, preview.text
            saved = await client.put(base+"/folder-threading", params=target, json=config)
            assert saved.status_code == 200, saved.text
            settings_view = await client.get(base+"/folder-threading", params=target)
            assert settings_view.json()["rules"] == config["rules"]
            thread_list = await client.get(base+"/folders/threads", params={**target,"archive_first":True})
            assert sorted(t["message_count"] for t in thread_list.json()["threads"]) == [1,2], thread_list.text
            detail = await client.get(base+"/archive/thread", params={**target,"email_id":quote})
            assert {m["archive_id"] for m in detail.json()["messages"]} == {quote,eta}, detail.text

            # The archive checklist must follow the configured thread rule
            # even though these originals have unrelated Message-IDs.
            request = {"anchor":{"email_id":quote, "folder":"INBOX",
                                 "archive_revision":detail.json()["archive_revision"]},
                       "destination_folder":remote}
            checklist = await client.post(base+"/archive/move/preview", json=request)
            assert checklist.status_code == 200, checklist.text
            plan = checklist.json()
            assert len(plan["rows"]) == 2 and sum(r["is_anchor"] for r in plan["rows"]) == 1
            assert all(r["state"] == "eligible" and r["scope"] == "archive_and_imap" for r in plan["rows"])
            selected = {"preview_id":plan["preview_id"], "selected_row_ids":[r["row_id"] for r in plan["rows"]]}
            moved = await client.post(base+"/archive/move/confirm", json=selected)
            assert moved.status_code == 200, moved.text
            assert [r["status"] for r in moved.json()["results"]] == ["moved", "moved"], moved.text
            assert (await client.post(base+"/archive/move/confirm", json=selected)).status_code == 409
            assert mail.select(boxes[remote].quoted_name().encode())[0] == "OK"
            assert len(mail.uid("search", None, "ALL")[1][0].split()) == 2
            assert mail.select("INBOX")[0] == "OK"
            assert len(mail.uid("search", None, "ALL")[1][0].split()) == 1
            async with AsyncSessionLocal() as db:
                for key in (quote, eta):
                    assert await db.get(ArchivedFolderMembership, (key, remote))
                    assert await db.get(ArchivedFolderMembership, (key, "INBOX")) is None

            async def move(email_id, source, dest):
                response = await client.post(f"{base}/archive/{email_id}/move",
                                             json={"source_folder":source,"destination_folder":dest})
                assert response.status_code == 200, response.text
                return response.json()["scope"]

            assert await move(other, "INBOX", remote_child) == "archive_and_imap"
            assert mail.select(boxes[remote_child].quoted_name().encode())[0] == "OK"
            status, hits = mail.uid("search", None, "ALL")
            uid, = hits[0].split()
            assert status == "OK"
            assert mail.uid("MOVE", uid, "INBOX")[0] == "OK"
            await scan()
            async with AsyncSessionLocal() as db:
                assert await db.get(ArchivedFolderMembership, (other,"INBOX"))
            assert mail.select("INBOX")[0] == "OK"
            status, hits = mail.uid("search", None, "HEADER", "Message-ID", '"<other@example.org>"')
            uid, = hits[0].split()
            assert status == "OK"
            assert mail.uid("store", uid, "+FLAGS.SILENT", r"(\Deleted)")[0] == "OK"
            assert mail.expunge()[0] == "OK"
            await scan()
            await scan()
            assert await move(other, "INBOX", local_child) == "archive"
            async with AsyncSessionLocal() as db:
                assert await db.get(ArchivedFolderMembership, (other,local_child))
            assert local_child not in {f.path for f in parse_folders(mail.list()[1])}

            # Another client can create an identically named mailbox after our local archive folder.
            collision = await create("archive", "ExternalCollision")
            assert mail.create(collision)[0] == "OK"
            append("external", "Only on the external server", collision)
            await scan()
            catalog = await client.get(base+"/folders", params={"archive_first":True,"unread":"deferred"})
            assert catalog.is_success, catalog.text
            conflict = next(folder for folder in catalog.json()["folders"] if folder["path"] == collision)
            assert conflict["folder_conflict"]
            async with AsyncSessionLocal() as db:
                assert await db.scalar(select(ArchivedFolderMembership.email_id)
                                       .where(ArchivedFolderMembership.folder == collision)) is None
            assert mail.rename(collision, "ResolvedCollision")[0] == "OK"
            await scan()
            async with AsyncSessionLocal() as db:
                location = await db.scalar(select(ArchivedFolderMembership.folder).join(Email)
                                           .where(Email.message_id == "<external@example.org>"))
                assert location == "ResolvedCollision"
