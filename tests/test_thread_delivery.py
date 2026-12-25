"""Wire-level acceptance test. Start via scripts/smoke_thread_delivery.py."""

import asyncio
import imaplib
import os
import ssl
from datetime import timedelta
from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import select

from src.config import settings
from src.api.workspace_reader import LiveCard, issue_read_selector
from src.db import AsyncSessionLocal, Email, init_db
from src.mail import draft_worker
from src.mail.archive import archive_status, sync_imap_archive
from src.mail.archive_workspace import workspace_archive
from src.mail.imap_client import IMAPClient
from src.main import app


@asynccontextmanager
async def panel_behind_nginx():
    # Login and uploads traverse the proxy and its nested file location.
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8000, lifespan="off",
                                          access_log=False, log_level="error"))
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serving.done():
                    await serving
                    raise RuntimeError("Panel did not start")
                await asyncio.sleep(.05)
        async with httpx.AsyncClient(base_url="https://127.0.0.1:8443", trust_env=False,
                                     verify=ssl.create_default_context(cafile="/fixture/cert.pem"),
                                     headers={"Sec-Fetch-Site":"same-origin"}, timeout=30) as client:
            yield client
    finally:
        server.should_exit = True
        await serving


def upload_payload(mode):
    # Cross nginx's default 1 MiB request limit with a binary attachment.
    return bytes(range(256)) * (4097 if mode == "new" else 1) + mode.encode()


async def scan(client=None):
    if client is None:
        client = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
    try:
        await client.connect(select_mailbox=False)
        async with AsyncSessionLocal() as db:
            await sync_imap_archive(client, db, settings.mail_storage_path)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
@pytest.mark.skipif(os.environ.get("TEST_THREAD_DELIVERY") != "1", reason="requires disposable TLS SMTP and IMAP")
async def test_new_mail_replies_and_forward_deliver_files_and_store_one_sent_copy(monkeypatch):
    assert settings.imap_host == settings.smtp_host == "127.0.0.1"
    assert settings.mail_storage_path == "/tmp/mail" and not settings.database_use_postgres
    await init_db()
    original = EmailMessage()
    original["Message-ID"] = "<original@example.org>"
    original["Subject"] = "Original"
    original["From"] = "Author <author@example.org>"
    original["Reply-To"] = "desk@example.org"
    original["To"] = "owner@example.org, buyer@example.org"
    original["Cc"] = "buyer@example.org, copy@example.org"
    original.set_content("Original note\n> Previous author: earlier request")
    original.add_attachment(b"forward this", maintype="application", subtype="octet-stream", filename="keep.txt")
    original.add_attachment(b"omit this", maintype="application", subtype="octet-stream", filename="omit.txt")
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login("smoke", settings.imap_password)
        assert mail.create("Sent")[0] == "OK"
        assert mail.create("Drafts")[0] == "OK"
        assert mail.append("INBOX", None, None, original.as_bytes(policy=policy.SMTP))[0] == "OK"
    # Reconnect the same worker, as in production. A stable second scan
    # must actually use UID FLAGS, not silently fall back to full headers.
    scanner = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
    await scan(scanner)
    with monkeypatch.context() as warm:
        full = scanner.all_folder_headers

        async def no_known_headers(total):
            assert not total, "Unexpected full read on a stable mailbox"
            return await full(total)

        warm.setattr(scanner, "all_folder_headers", no_known_headers)
        await scan(scanner)
        assert archive_status["state"] == "ready"
    async with AsyncSessionLocal() as db:
        anchor = (await db.scalars(select(Email.id))).one()
        snapshot = workspace_archive.current(db)
        folder = next(f for f in snapshot.folders if f.path == "INBOX")
        live = snapshot.index.locations[anchor][0]
        token = issue_read_selector(LiveCard(folder, live.uid_validity, live.uid, False))
        assert token
    base = "/api/workspace/compose"
    expected = {}
    async with panel_behind_nginx() as client:
        login = await client.post("/login", data={"username":settings.app_auth_username, "next":"/",
                                                 "password":settings.app_auth_password.get_secret_value()})
        assert login.status_code == 303
        async def thread_has_draft():
            response = await client.get("/api/workspace/folders/threads", params={"path": "INBOX", "archive_first": True})
            assert response.status_code == 200
            row, = response.json()["threads"]
            return row["has_draft"]

        monkeypatch.setattr(draft_worker, "SETTLE", timedelta(0))

        async def check_drafts(expected_count):
            assert await draft_worker.sync_drafts(AsyncSessionLocal, settings.mail_storage_path) == 0
            with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as box:
                box.login("smoke", settings.imap_password)
                status, count = box.select("Drafts", readonly=True)
                assert status == "OK" and int(count[0]) == expected_count
                if expected_count:
                    flags = box.fetch("1", "(FLAGS)")[1][0]
                    assert b"\\Draft" in flags and b"\\Seen" in flags

        for mode in ("reply", "reply_all", "forward", "new"):
            source = {"read_binding":token} if mode == "forward" else {"archive_id":anchor}
            opened = (await client.post(base+"/new", json={"request_id":str(uuid4())}) if mode == "new" else
                      await client.post(base+"/open", json={"source":source, "mode":mode}))
            assert opened.status_code == 200, opened.text
            draft = opened.json()
            assert await thread_has_draft() == (mode != "new")
            if mode == "reply":
                assert draft["to"] == ["desk@example.org"] and not draft["cc"]
            if mode == "reply_all":
                assert set(draft["to"]+draft["cc"]) == {"desk@example.org","buyer@example.org","copy@example.org"}
            if mode == "forward":
                assert not draft["to"] and "Original note" in draft["body"]
            ids = [file["id"] for file in draft["attachments"] if file["name"] == "keep.txt"]
            url = base+"/"+draft["id"]
            payload = upload_payload(mode)
            uploaded = await client.post(url+"/files", params={"version":draft["version"]}, content=payload,
                                         headers={"Content-Type":"application/octet-stream",
                                                  "X-File-Name":quote("Счёт №1.bin")})
            assert uploaded.status_code == 200, uploaded.text
            update = await client.put(url, json={
                "version":uploaded.json()["version"], "to":draft["to"] or ["recipient@example.org"], "cc":draft["cc"],
                "bcc":[], "subject":"Edited "+mode, "body":"**Ready**\n"+draft["body"], "attachment_ids":ids,
            })
            assert update.status_code == 200, update.text
            version = {"version":update.json()["version"]}
            await check_drafts(1)
            await scan()
            async with AsyncSessionLocal() as db:
                current = workspace_archive.current(db)
                assert current and current.coverage["INBOX"].validity == live.uid_validity
                assert not current.index.live_uids.get("Drafts")
            if mode == "new":
                updated = await client.put(url, json={
                    "version": version["version"], "to": update.json()["to"], "cc": [], "bcc": [],
                    "subject": update.json()["subject"], "body": update.json()["body"], "attachment_ids": ids,
                })
                assert updated.status_code == 200
                version = {"version": updated.json()["version"]}
                await check_drafts(1)
            queued = await client.post(url+"/send", params={"background": True}, json=version)
            assert queued.status_code == 202 and queued.json()["status"] == "sending", queued.text
            # A second browser submission with the original version must
            # observe the same delivery, even while the worker is in SMTP.
            duplicate = await client.post(url+"/send", params={"background": True}, json=version)
            assert duplicate.status_code in {200, 202, 409}, duplicate.text
            async with asyncio.timeout(45):
                while True:
                    state = await client.get(url+"/status")
                    assert state.status_code == 200, state.text
                    if state.json()["status"] not in {"sending", "copy_pending"}:
                        break
                    await asyncio.sleep(.15)
            sent = await client.get(url)
            assert sent.status_code == 200 and sent.json()["status"] == "sent", sent.text
            await check_drafts(0)
            assert not await thread_has_draft()
            repeated = await client.post(url+"/send", json=version)
            assert repeated.status_code in {200,409}
            expected[sent.json()["message_id"]] = mode
        assert len(expected) == 4
        # Sent-folder updates cannot discard the already readable INBOX while
        # the archive worker is catching up. Keep browsing with the old index.
        thread_url = "/api/workspace/archive/thread"
        origin = {"path": "INBOX", "email_id": anchor}
        before_scan = await client.get(thread_url, params=origin)
        assert before_scan.is_success, before_scan.text
        await scan(scanner)
        conversation = await client.get(thread_url, params=origin)
        assert conversation.is_success, conversation.text
        identifiers = [item["message_id"] for item in conversation.json()["messages"]]
        for message_id, mode in expected.items():
            assert identifiers.count(message_id) == int(mode != "new")

    async with httpx.AsyncClient(base_url="http://127.0.0.1:8025", trust_env=False) as sink:
        delivered = (await sink.get("/api/v1/messages")).json()
        assert delivered["total"] == 4
        for item in delivered["messages"]:
            raw = await sink.get("/api/v1/message/"+item["ID"]+"/raw")
            raw.raise_for_status()
            msg = BytesParser(policy=policy.default).parsebytes(raw.content)
            mode = expected[str(msg["Message-ID"])]
            assert msg["Subject"] == "Edited "+mode
            assert "Ready" in msg.get_body(preferencelist=("plain",)).get_content()
            assert msg.get_body(preferencelist=("html",)) is not None
            if mode in {"reply", "reply_all"}:
                plain = msg.get_body(preferencelist=("plain",)).get_content()
                assert "> Original note" in plain and "> > Previous author: earlier request" in plain
                assert "<blockquote>" in msg.get_body(preferencelist=("html",)).get_content()
            if mode == "new":
                assert "In-Reply-To" not in msg and "References" not in msg
            elif mode != "forward":
                assert msg["In-Reply-To"] == original["Message-ID"] and original["Message-ID"] in msg["References"]
            attachments = [(a.get_filename(), a.get_payload(decode=True)) for a in msg.iter_attachments()]
            expected_files = [("Счёт №1.bin", upload_payload(mode))]
            if mode == "forward":
                expected_files.append(("keep.txt", b"forward this"))
            assert sorted(attachments) == sorted(expected_files)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Email.message_id, Email.id))).all()
        assert len(rows) == 5 and set(dict(rows)) == {str(original["Message-ID"]), *expected}
        index = workspace_archive.current(db).index
        independent = next(email_id for mid, email_id in rows if expected.get(mid) == "new")
        assert set(index.groups[False][anchor]) == set(dict(rows).values()) - {independent}
        assert len(index.by_folder["Sent"]) == 4
