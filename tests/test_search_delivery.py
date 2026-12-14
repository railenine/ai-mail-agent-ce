"""Verify exact search hits against a disposable TLS mailbox and its separate archive."""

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
from src.main import app
from src.mail import imap_search
from test_thread_delivery import scan


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_PANEL_SEARCH") != "1", reason="requires disposable TLS IMAP")
async def test_exact_message_search_across_storage_and_live_mail(monkeypatch):
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "search-smoke"
    # Exercise multiple real IMAP sequence windows using a small disposable mailbox.
    monkeypatch.setattr(imap_search, "UID_WINDOW", 12)
    await init_db()
    term = "серебро"
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        assert mail.create("Projects")[0] == "OK"

        def append(folder, key, subject, body, *, reply=False, seen=False):
            message = EmailMessage()
            message["From"] = f"{key}@example.org"
            message["To"] = "recipient@example.org"
            message["Subject"] = subject
            message["Message-ID"] = f"<{key}@example.org>"
            if reply:
                message["In-Reply-To"] = message["References"] = "<original@example.org>"
            message.set_content(body)
            if key in {"reply", "live"}:
                message.add_attachment(b"fixture", maintype="application", subtype="octet-stream", filename="report.bin")
            elif key == "original":
                message.add_alternative("<p>Order</p><img src='cid:logo'>", subtype="html")
                message.get_payload()[-1].add_related(b"logo", maintype="image", subtype="png",
                                                     filename="logo.png", disposition="inline", cid="<logo>")
            assert mail.append(folder, r"(\Seen)" if seen else None, None, message.as_bytes(policy=policy.SMTP))[0] == "OK"

        def seen_uids(folder):
            assert mail.select(folder, readonly=True)[0] == "OK"
            status, data = mail.uid("search", None, "SEEN")
            assert status == "OK"
            return data[0].split()

        append("INBOX", "original", "Один заказ", term)
        append("Projects", "reply", "Re: Один заказ", term, reply=True, seen=True)
        for n in range(52):
            append("INBOX", f"filler-{n}", f"Unrelated {n}", "Synthetic fixture")
        await scan()
        async with AsyncSessionLocal() as db:
            ids = dict((await db.execute(select(Email.message_id, Email.id))).all())
        original, reply = ids["<original@example.org>"], ids["<reply@example.org>"]
        append("Projects", "live", "Один заказ", term + " live only")
        before = {folder: seen_uids(folder) for folder in ("INBOX", "Projects")}
        base = "/api/workspace"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                                     headers={"Origin": "https://localhost", "Sec-Fetch-Site": "same-origin"}) as client:
            login = await client.post("/login", data={"username": settings.app_auth_username, "next": "/",
                                                      "password": settings.app_auth_password.get_secret_value()})
            assert login.status_code == 303

            async def search(scope, **extra):
                request = {"scope": scope, "q": term, "limit": 1, **extra}
                hits, cursors = [], set()
                for _ in range(16):
                    response = await client.post(base + "/search", json=request)
                    assert response.status_code == 200, response.text
                    page = response.json()
                    assert len(page["results"]) <= 1
                    hits.extend(page["results"])
                    cursor = page["next_cursor"]
                    if not cursor:
                        return hits
                    assert cursor not in cursors
                    cursors.add(cursor)
                    request["cursor"] = cursor
                pytest.fail("The small synthetic mailbox should be exhausted")

            assert [r["archive_id"] for r in await search("folder", source="archive", path="INBOX")] == [original]
            assert sorted(r["archive_id"] for r in await search("archive")) == sorted([original, reply])
            assert [r["archive_id"] for r in await search("archive", filter="unread")] == [original]
            target, = await search("folder", source="archive", path="Projects")
            assert target["has_attachments"] is True
            async def open_message(**params):
                detail = await client.get(base + "/search/message", params=params)
                assert detail.status_code == 200, detail.text
                assert "no-store" in detail.headers["cache-control"]
                message, = detail.json()["messages"]
                return message

            archived = await open_message(email_id=target["archive_id"], path="Projects")
            assert archived["archive_id"] == reply and archived["folder"] == "Projects"
            assert archived["has_attachments"] and not archived["unread"]
            original_hit = await open_message(email_id=original)
            assert original_hit["archive_id"] == original and original_hit["unread"]
            thread = await client.get(base + "/archive/linked-thread", params={"email_id": target["archive_id"]})
            assert thread.status_code == 200
            assert {r["archive_id"] for r in thread.json()["messages"]} >= {original, reply}
            live_hits = await search("imap")
            assert len(live_hits) == 3, live_hits
            assert all(hit["has_attachments"] == (hit["folder"] == "Projects") for hit in live_hits)
            assert len({(r["folder"], r["uid_validity"], r["uid"]) for r in live_hits}) == 3
            assert len(await search("folder", source="imap", path="INBOX")) == 1
            assert len(await search("imap", filter="unread")) == 2
            changed = await client.patch(f"/api/emails/{reply}/favorite", json={"is_favorite": True})
            assert changed.status_code == 200
            starred, = await search("imap", filter="favorite")
            assert starred["folder"] == "Projects"
            async def open_live(hit):
                detail = await client.get(base + "/folders/messages", params={
                    "path": hit["folder"], "uid_validity": hit["uid_validity"], "uids": str(hit["uid"]),
                    "live_only": True, "layout": "lazy",
                })
                assert detail.status_code == 200, detail.text
                return detail.json()["messages"]

            conversation = await open_live(starred)
            assert {"original@example.org", "reply@example.org"} <= {m["sender"] for m in conversation}
            assert await search("archive", q="live only") == []
            exact, = await search("imap", q="live only")
            location = {key: exact[key] for key in ("folder", "uid_validity", "uid")}
            live = await open_message(path=exact["folder"], uid_validity=exact["uid_validity"], uid=exact["uid"])
            assert live["observed_location"] == location and live["read_binding"]
            assert live["unread"] and live["has_attachments"] and "live only" in live["body_text"]
            matching = [m for m in await open_live(exact) if m["observed_location"] == location]
            assert len(matching) == 1 and "live@example.org" in matching[0]["sender"]
            assert {folder: seen_uids(folder) for folder in before} == before
