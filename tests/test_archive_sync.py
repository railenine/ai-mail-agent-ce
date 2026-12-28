"""Synthetic, independent replicas. No IMAP connection or real files."""
from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import delete, text, update

from src.api import archive_sync, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership as Membership, Email, EmailMailbox
from src.mail import archive_changes
from src.mail.archive_workspace import workspace_archive
from src.main import app
from test_attachment_downloads import FILENAME, LOCATION, attachment_client, download_url, original
from test_folder_threading import panel

pytestmark = pytest.mark.asyncio
SYNC = "archive/sync"
BULK = SYNC + "/threads"


async def seed(db, *keys):
    for i in keys:
        db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="test@example.test",
                     subject=f"Private subject {i}", body_text=f"Private body {i}", raw_archive_path=f"{i}.eml"))
        await db.flush()
        db.add(Membership(email_id=i, folder="INBOX"))


async def poll(http, cursor=None, limit=500):
    r = await http.post(SYNC, json=dict(cursor=cursor, limit=limit))
    assert r.status_code == 200, r.text[:200]
    assert "no-store" in r.headers["cache-control"]
    assert "Private" not in r.text and "@example.test" not in r.text
    data = r.json()
    assert len(data["changes"]) <= limit
    assert data["mode"] in ("snapshot", "delta")
    return data


async def test_fenced_snapshot_and_delta_with_concurrent_edits_and_retry(panel):
    http, sessions = panel
    async with sessions.begin() as db:
        await seed(db, 1, 2, 3)
    p1 = await poll(http, limit=1)
    assert p1["mode"] == "snapshot" and p1["more"]
    assert [r["id"] for r in p1["changes"]] == [1]
    async with sessions.begin() as db:
        await db.execute(update(Email).where(Email.id == 2).values(is_important=True))
        await db.execute(update(Email).where(Email.id == 3).values(archive_trashed_at=datetime.now(UTC)))
        await seed(db, 4)
    other = await poll(http)
    assert {r["id"] for r in other["changes"]} == {1, 2, 4}
    p2 = await poll(http, p1["next_cursor"])
    assert [r["id"] for r in p2["changes"]] == [2, 3] and not p2["more"]
    assert not p2["changes"][0]["is_important"]
    cursor = p2["next_cursor"]
    first = await poll(http, cursor, 1)
    assert first["mode"] == "delta" and first["more"]
    mark, = first["changes"]
    assert mark["id"] == 2 and mark["is_important"] and not mark["structural"]
    async with sessions.begin() as db:
        await db.execute(update(Email).where(Email.id == 3).values(archive_trashed_at=None))
        await db.execute(update(Email).where(Email.id == 4).values(is_favorite=True))
    later = await poll(http, other["next_cursor"])
    assert [r["id"] for r in later["changes"]] == [3, 4]
    second = await poll(http, first["next_cursor"])
    assert second["changes"][0] == {"op": "remove", "id": 3}
    assert not second["changes"][1]["is_favorite"]
    assert (await poll(http, first["next_cursor"]))["changes"] == second["changes"]
    catchup = await poll(http, second["next_cursor"])
    assert catchup["changes"] == later["changes"]
    assert not (await poll(http, catchup["next_cursor"]))["changes"]
    # A client that missed both versions needs the new message, not just its star.
    latest = await poll(http, cursor)
    assert latest["changes"][-1]["structural"] and latest["changes"][-1]["is_favorite"]


async def test_moves_and_detached_read_status_no_heartbeat_or_rollback(panel):
    http, sessions = panel
    async with sessions.begin() as db:
        await seed(db, 1)
        db.add(EmailMailbox(email_id=1, **LOCATION, last_seen_at=datetime.now(UTC), is_read=False))
    one = await poll(http)
    assert one["changes"][0]["unread"]
    async with sessions() as db:
        await db.execute(update(Email).values(is_favorite=True))
        await db.rollback()
    async with sessions.begin() as db:
        await db.execute(update(EmailMailbox).values(last_seen_at=datetime.now(UTC)))
        await db.execute(update(Email).values(is_important=False))
    assert not (await poll(http, one["next_cursor"]))["changes"]
    async with sessions.begin() as db:
        await db.execute(update(Membership).values(is_read=True))
    two = await poll(http, one["next_cursor"])
    assert not two["changes"][0]["unread"] and not two["changes"][0]["structural"]
    async with sessions.begin() as db:
        await db.execute(delete(EmailMailbox))
        await db.execute(update(Membership).values(folder="Archive"))
    moved = await poll(http, two["next_cursor"])
    row, = moved["changes"]
    assert row["structural"] and row["folders"] == ["Archive"] and not row["unread"]
    async with sessions.begin() as db:
        await db.execute(delete(Membership))
        await db.execute(delete(Email))
    gone = await poll(http, moved["next_cursor"])
    assert gone["changes"] == [{"op": "remove", "id": 1}]
    assert not (await poll(http))["changes"]


async def test_cursor_invalidations_and_pruning(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        await seed(db, 1, 2)
    async def invalid(token):
        res = await http.post(SYNC, json={"cursor": token})
        assert res.status_code == 410 and res.json()["detail"]["code"] == "cursor_expired"
    start = await poll(http)
    cursor = start["next_cursor"]
    await invalid(cursor + "x")
    await invalid("é")
    with monkeypatch.context() as patch:
        patch.setattr(archive_sync, "reader_account_context", lambda: "0" * 64)
        await invalid(cursor)
    r = await http.put("folder-threading", params={"path": "INBOX"},
                       json={"mode": "separate", "rules": [], "revision": 0})
    assert r.status_code == 200, r.text
    await invalid(cursor)
    snapshot = await poll(http)
    async with sessions.begin() as db:
        await db.execute(update(Email).where(Email.id == 2).values(archive_trashed_at=datetime.now(UTC)))
    end = await poll(http, snapshot["next_cursor"])
    future = int(archive_sync.time.time()) + archive_changes.RETENTION + 3601
    clock = SimpleNamespace(time=lambda: future)
    monkeypatch.setattr(archive_sync, "time", clock)
    monkeypatch.setattr(archive_changes, "time", clock)
    await invalid(end["next_cursor"])
    async with sessions() as db:
        assert await db.scalar(text("select count(*) from archive_sync_log")) == 1
    assert [r["id"] for r in (await poll(http))["changes"]] == [1]


async def test_batch_matches_singleton_reader_and_rejects_stale_members(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        await seed(db, 1, 2)
    body = {"path": "INBOX", "ids": [2, 1]}
    reply = await http.post(BULK, json=body)
    assert reply.status_code == 200, reply.text
    for key, branch in zip(body["ids"], reply.json()["items"], strict=True):
        detail = await http.get("archive/thread", params={"path": "INBOX", "email_id": key, "mirror": "true"})
        assert detail.json() == branch
        assert branch["messages"][0]["body_text"] == f"Private body {key}"
    assert (await http.post(BULK, json={**body, "ids": [2, 10]})).status_code == 409
    for ids in ([], [1, 1], [True], [0], list(range(1, 66))):
        assert (await http.post(BULK, json={**body, "ids": ids})).status_code == 422
    async with sessions.begin() as db:
        await db.execute(update(Email).values(body_text=None, body_html="<p>Добрый день!</p>"))
    html = await http.post(BULK, json=body)
    assert html.json()["items"][0]["messages"][0]["body_text"] == "Добрый день!"
    with monkeypatch.context() as patch:
        patch.setattr("src.api.workspace._html_text", lambda _: ("", "html_unreadable"))
        broken = await http.post(BULK, json=body)
        assert broken.json()["items"][0]["messages"][0]["truncated"]
    monkeypatch.setattr(archive_sync, "MAX_DETAILS", 45)
    monkeypatch.setattr("src.api.workspace.archived_messages",
                        lambda *args, **kwargs: pytest.fail("Oversize HTML must be rejected before loading"))
    assert (await http.post(BULK, json=body)).status_code == 413
    for bad in ({"limit": 501}, {"limit": False}, {"foo": 1}, {"cursor": "x"*1025}):
        assert (await http.post(SYNC, json=bad)).status_code == 422
    assert (await http.post(SYNC, headers={"Sec-Fetch-Site": "cross-site"}, json={})).status_code == 403


async def test_detail_budget_requires_opt_in_and_never_returns_a_partial_index(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        await seed(db, 1, 2)
    assert settings.mail_archive_index_profile == "standard"
    monkeypatch.setattr("src.mail.archive_workspace.MAX_LOCATIONS", 1)
    body = {"path": "INBOX", "ids": [2, 1]}
    assert len((await poll(http))["changes"]) == 2
    assert (await http.post(BULK, json=body)).status_code == 503
    workspace_archive.invalidate()
    monkeypatch.setattr(settings, "mail_archive_index_profile", "large")
    assert len((await http.post(BULK, json=body)).json()["items"]) == 2
    workspace_archive.invalidate()
    monkeypatch.setattr("src.mail.archive_workspace.LARGE_INDEX_LIMITS", (2, 100))
    assert (await http.post(BULK, json=body)).status_code == 503


async def test_owner_session_required(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("fake-owner-password"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://localhost/api/workspace/") as http:
        for path in (SYNC, BULK):
            assert (await http.post(path, json={})).status_code == 401


async def test_binary_only_on_explicit_verified_request(attachment_client, monkeypatch):
    http, insert, sessions = attachment_client
    http.headers["Sec-Fetch-Site"] = "same-origin"
    for field in ("app_auth_enabled", "mail_sync_on_start", "imap_enabled"):
        monkeypatch.setattr(settings, field, True)
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))
    workspace_archive.invalidate()
    try:
        binary = b"fixture file bytes" * 100
        raw = original((binary, FILENAME, "attachment"))
        key = await insert(raw=raw, indexed=True, location=LOCATION, body_html="<p>Only text</p>")
        async with sessions.begin() as db:
            db.add(Membership(email_id=key, folder="INBOX"))
        res = await http.post("/api/workspace/" + SYNC, json={})
        assert res.json()["changes"][0]["has_attachments"] and FILENAME not in res.text
        monkeypatch.setattr("src.api.workspace.read_verified_original",
                            lambda *args, **kwargs: pytest.fail("No MIME decode for indexed originals"))
        r = await http.get("/api/workspace/archive/thread",
                           params={"path": "INBOX", "email_id": key, "mirror": "true"})
        assert r.status_code == 200, r.text
        msg, = r.json()["messages"]
        assert not msg["formatted"] and b64encode(binary) not in r.content
        part, = msg["attachment_downloads"]
        assert part["original_sha256"] == sha256(raw).hexdigest()
        assert (await http.get(download_url(key, part["part_id"], b"stale"))).status_code == 404
        url = download_url(key, part["part_id"], raw)
        assert (await http.get(url)).content == binary
        async with sessions.begin() as db:
            await db.execute(update(Email).values(archive_trashed_at=datetime.now(UTC)))
        assert (await http.get(url)).status_code == 404
    finally:
        workspace_archive.invalidate()
