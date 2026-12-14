"""Verify that the folder list, archive and live IMAP agree on a cross-folder thread."""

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
from test_thread_delivery import scan


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_MESSAGE_MARKS") != "1", reason="requires disposable TLS IMAP")
async def test_marks_follow_the_message_and_the_cross_folder_thread():
    assert settings.imap_host == "127.0.0.1" and settings.imap_user == "marks-smoke"
    await init_db()
    folders = ["INBOX", "Projects", "Projects", "INBOX"]
    with imaplib.IMAP4_SSL("127.0.0.1", 993, ssl_context=ssl.create_default_context(), timeout=8) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        assert mail.create("Projects")[0] == "OK"
        for n, folder in enumerate(folders):
            message = EmailMessage()
            message["From"] = "alice@example.org"
            message["To"] = "bob@example.org"
            message["Subject"] = ["Order 47", "Re: Order 47", "Re: Order 47", "Unrelated"][n]
            message["Message-ID"] = f"<marks-{n}@example.org>"
            if n in (1, 2):
                message["In-Reply-To"] = "<marks-0@example.org>"
                message["References"] = "<marks-0@example.org>"
            message.set_content(f"Synthetic letter {n}")
            assert mail.append(folder, None, None, message.as_bytes(policy=policy.SMTP))[0] == "OK"
    base = "/api/workspace"
    client_options = dict(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                          headers={"Origin": "https://localhost", "Sec-Fetch-Site": "same-origin"})

    async def login(client):
        response = await client.post("/login", data={"username": settings.app_auth_username, "next": "/",
                                                      "password": settings.app_auth_password.get_secret_value()})
        assert response.status_code == 303

    async def get(client, url, **params):
        response = await client.get(base + url, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    async with httpx.AsyncClient(**client_options) as client:
        await login(client)
        live = await get(client, "/folders/threads", path="INBOX", live_only=True,
                         representative="body", counts="deferred")
        fresh = next(row for row in live["threads"] if row["subject"] == "Unrelated")
        mark = await client.patch(base + "/message-marks", json={
            "read_binding": fresh["read_binding"], "is_favorite": True,
        })
        assert mark.status_code == 200, mark.text
        await scan()
        async with AsyncSessionLocal() as db:
            ids = dict((await db.execute(select(Email.message_id, Email.id))).all())
        first, second, third, unrelated = [ids[f"<marks-{n}@example.org>"] for n in range(4)]
        imported = await get(client, "/archive/thread", path="INBOX", email_id=unrelated)
        assert imported["messages"][0]["is_favorite"]
        cleared = await client.patch(f"/api/emails/{unrelated}/favorite", json={"is_favorite": False})
        assert cleared.status_code == 200
        for email_id, status in zip((first, second, third), ("todo", "in_progress", "done"), strict=True):
            changed = await client.patch(f"/api/emails/{email_id}/follow-up", json={"follow_up": status})
            assert changed.status_code == 200
        changed = await client.patch(f"/api/emails/{second}/favorite", json={"is_favorite": True})
        assert changed.status_code == 200
        opened = await client.post(base + "/compose/open", json={"source": {"archive_id": third}, "mode": "reply"})
        assert opened.status_code == 200, opened.text
        draft = opened.json()
    await scan()
    async with httpx.AsyncClient(**client_options) as client:
        await login(client)
        for live_only in (False, True):
            rows = (await get(client, "/favorites", live_only=live_only))["threads"]
            assert len(rows) == 1, rows
            row = rows[0]
            assert row["favorite_count"] == 1 and row["has_draft"]
            assert row["follow_up_counts"] == {"todo": 1, "in_progress": 1, "done": 1}
        page = await get(client, "/folders/threads", path="INBOX", archive_first=True, favorites_only=True)
        assert len(page["threads"]) == 1 and page["threads"][0]["has_draft"]
        details = await get(client, "/archive/thread", path="INBOX", email_id=first)
        messages = {m["archive_id"]: m for m in details["messages"]}
        assert set(messages) == {first, second, third}
        assert [messages[i]["follow_up"] for i in (first, second, third)] == ["todo", "in_progress", "done"]
        assert [messages[i]["is_favorite"] for i in (first, second, third)] == [False, True, False]
        discarded = await client.delete(base + "/compose/" + draft["id"], params={"version": draft["version"]})
        assert discarded.status_code == 204
        assert not (await get(client, "/favorites"))["threads"][0]["has_draft"]
        assert (await client.patch(f"/api/emails/{second}/favorite", json={"is_favorite": False})).status_code == 200
        assert (await get(client, "/favorites"))["threads"] == []
