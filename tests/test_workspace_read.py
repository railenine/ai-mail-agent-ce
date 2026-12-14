import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace_read, workspace_reader
from src.api.mail_search import Search, archive_page
from src.api.workspace_reader import LiveCard, issue_body_selector, issue_read_selector, reader_key
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db, get_engine, init_db
from src.mail.archive import archive_folder_lock
from src.mail.archive_workspace import FolderCoverage, account, workspace_archive
from src.mail.folders import MailboxFolder
from src.main import app

URL = "/api/workspace/message-read"
FOLDER = MailboxFolder("INBOX", "/", True, wire_name=b"INBOX")


@pytest_asyncio.fixture
async def read_panel(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(workspace_archive, "snapshot", None)
    monkeypatch.setattr(workspace_archive, "_local_snapshot", None)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    try:
        await init_db(engine)
        async with sessions.begin() as db:
            for uid in (1, 2, 3):
                db.add(Email(id=uid, message_id=f"<{uid}@example.test>", sender="reader@example.test",
                             subject="Synthetic thread", body_text="Synthetic", raw_archive_path=f"{uid}.eml",
                             imap_identifiers=["<1@example.test>"] if uid != 1 else []))
                await db.flush()
                db.add(ArchivedFolderMembership(email_id=uid, folder="INBOX",
                                               last_live_epoch=9 if uid != 3 else None))
                if uid != 3:
                    db.add(EmailMailbox(email_id=uid, folder="INBOX", uid=uid, uid_validity=9,
                                        last_seen_at=datetime.now(timezone.utc)))
        async with sessions() as db:
            await workspace_archive.publish(db, account(db, tmp_path), workspace_archive.generation,
                                            [FOLDER], False, {"INBOX": FolderCoverage.from_unread_flags(
                                                9, [(1, True), (2, True)])})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers={"Sec-Fetch-Site": "same-origin"}) as client:
            yield client, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_catalog_distinguishes_detached_pending_and_server_confirmed_reads(read_panel, monkeypatch):
    client, _ = read_panel
    monkeypatch.setattr(settings, "imap_enabled", True)
    store = AsyncMock(side_effect=workspace_read.HTTPException(503, detail="Offline"))
    monkeypatch.setattr(workspace_read, "live_seen", store)

    async def counts():
        response = await client.get("/api/workspace/folders", params={"archive_first":"true","unread":"full"})
        response.raise_for_status()
        inbox = next(row for row in response.json()["folders"] if row["path"] == "INBOX")
        return inbox["unread_count"], inbox["imap_unread_count"]

    assert await counts() == (3, 2)
    assert (await client.post(URL, json={"archive_id":3, "folder":"INBOX"})).json()["imap"] == "archive_only"
    assert await counts() == (2, 2)
    assert (await client.post(URL, json={"archive_id":1, "folder":"INBOX"})).json()["imap"] == "pending"
    assert await counts() == (1, 2)
    store.side_effect = None
    assert (await client.post(URL, json={"archive_id":1, "folder":"INBOX"})).json()["imap"] == "synced"
    assert await counts() == (1, 1)


@pytest.mark.asyncio
async def test_external_flags_on_existing_archive_across_readers(read_panel):
    client, sessions = read_panel
    async with sessions.begin() as db:
        # A scan recorded an external read of 1 and external unread of 2.
        # Their old logical rows still carry the opposite values.
        (await db.get(EmailMailbox, 1)).is_read = True
        (await db.get(ArchivedFolderMembership, (1, "INBOX"))).is_read = True
        (await db.get(Email, 2)).is_read = True
        (await db.get(ArchivedFolderMembership, (3, "INBOX"))).is_read = True
        db.add(Email(id=4, message_id="<old@example.test>", sender="reader@example.test",
                     subject="Synthetic old", is_read=True))

    url = "/api/workspace/threads"
    virtual = "/api/workspace/agent-folders"
    created = await client.post(virtual, json={"name":"Test", "match":"all", "flatten_threads":True,
        "filters":[{"field":"sender", "operator":"contains", "value":"reader@"}]})
    created.raise_for_status()
    view = f"{virtual}/{created.json()['id']}/threads"

    async def verify(unread_ids):
        response = await client.get(url, params={"unread":True})
        response.raise_for_status()
        assert {r["key"] for r in response.json()["threads"]} == {f"email-{i}" for i in unread_ids}
        listing = (await client.get(view)).json()["threads"]
        assert {r["anchor_id"] for r in listing if r["unread"]} == unread_ids
        for i in (1, 2, 3, 4):
            card = (await client.get(f"{url}/email-{i}")).json()[0]
            virtual_card = (await client.get(f"{view}/{i}/messages")).json()["messages"][0]
            assert card["unread"] == virtual_card["unread"] == (i in unread_ids)
        async with sessions() as db:
            results, _, _ = await archive_page(db, Search(scope="archive", q="Synthetic", filter="unread"), None)
            assert {r["archive_id"] for r in results} == unread_ids
        return {r["archive_id"]: r["folder"] for r in results}

    assert await verify({2}) == {2:"INBOX"}
    async with sessions.begin() as db:
        db.add(ArchivedFolderMembership(email_id=1, folder="Other", is_read=False))
    assert await verify({1, 2}) == {1:"Other", 2:"INBOX"}
    card = (await client.get(f"{url}/email-1")).json()[0]
    assert card["folder"] == "Other" and card["archive_folder_detached"]
    async with sessions() as db:
        assert not (await db.get(Email, 1)).is_read and (await db.get(Email, 2)).is_read


@pytest.mark.asyncio
async def test_open_only_target_syncs_verified_location(read_panel, monkeypatch):
    client, sessions = read_panel
    store = AsyncMock()
    monkeypatch.setattr(workspace_read, "live_seen", store)
    payload = {"archive_id": 1, "folder": "INBOX"}
    for _ in range(2):
        response = await client.post(URL, json=payload)
        assert response.json() == {"is_read": True, "imap": "synced"}
    assert all(call.args[0].location == {"folder": "INBOX", "uid_validity": 9, "uid": 1}
               for call in store.await_args_list)
    assert workspace_archive.snapshot.index.unread["INBOX"] == 2
    async with sessions() as db:
        assert (await db.get(Email, 1)).is_read
        assert (await db.get(ArchivedFolderMembership, (1, "INBOX"))).is_read
        assert (await db.get(EmailMailbox, 1)).is_read
        assert not (await db.get(Email, 2)).is_read
        assert not (await db.get(EmailMailbox, 2)).is_read


@pytest.mark.asyncio
async def test_detached_and_offline_archive_read_remain_visible(read_panel, monkeypatch):
    client, sessions = read_panel
    store = AsyncMock(side_effect=workspace_read.HTTPException(503, detail="Offline"))
    monkeypatch.setattr(workspace_read, "live_seen", store)
    assert (await client.post(URL, json={"archive_id": 3, "folder": "INBOX"})).json()["imap"] == "archive_only"
    store.assert_not_awaited()
    assert (await client.post(URL, json={"archive_id": 1, "folder": "INBOX"})).json()["imap"] == "pending"
    async with sessions() as db:
        assert (await db.get(Email, 1)).is_read
        assert not (await db.get(EmailMailbox, 1)).is_read
    detail = await client.get("/api/workspace/archive/thread", params={"email_id": 1, "path": "INBOX"})
    assert detail.status_code == 200
    messages = {m["archive_id"]: m for m in detail.json()["messages"]}
    assert not messages[1]["unread"] and messages[1]["read_sync_pending"]
    assert messages[2]["unread"] and not messages[2]["read_sync_pending"]
    assert not messages[3]["unread"] and not messages[3]["read_sync_pending"]
    generic = await client.get("/api/workspace/threads/email-1")
    assert generic.status_code == 200
    assert not generic.json()[0]["unread"] and generic.json()[0]["read_sync_pending"]
    store.side_effect = None
    assert (await client.post(URL, json={"archive_id": 1, "folder": "INBOX"})).json()["imap"] == "synced"
    assert not (await client.get("/api/workspace/threads/email-1")).json()[0]["read_sync_pending"]
    retry = await client.get("/api/workspace/archive/thread", params={"email_id": 1, "path": "INBOX"})
    assert not next(m for m in retry.json()["messages"] if m["archive_id"] == 1)["read_sync_pending"]


@pytest.mark.asyncio
async def test_live_requires_current_account_bound_write_selector(read_panel, monkeypatch):
    client, sessions = read_panel
    card = LiveCard(FOLDER, 9, 2, False)
    store = AsyncMock()
    monkeypatch.setattr(workspace_read, "live_seen", store)
    assert (await client.post(URL, json={"read_binding": issue_body_selector(card, reader_key())})).status_code == 409
    token = issue_read_selector(card)
    assert (await client.post(URL, json={"read_binding": token},
                              headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    store.assert_not_awaited()
    assert (await client.post(URL, json={"read_binding": token})).json()["imap"] == "synced"
    async with sessions() as db:
        assert (await db.get(Email, 2)).is_read
        assert not (await db.get(Email, 1)).is_read
    monkeypatch.setattr(settings, "imap_user", "other@example.test")
    assert (await client.post(URL, json={"read_binding": token})).status_code == 409
    assert store.await_count == 1


@pytest.fixture
def scan_lock(monkeypatch):
    assert workspace_read.archive_folder_lock is archive_folder_lock
    waiting = asyncio.Event()
    lock = asyncio.Lock()
    acquire = lock.acquire

    async def observe():
        if lock.locked():
            waiting.set()
        return await acquire()

    monkeypatch.setattr(lock, "acquire", observe)
    monkeypatch.setattr(workspace_read, "archive_folder_lock", lock)
    return lock, waiting


@pytest.mark.asyncio
async def test_read_waits_through_scan_and_goes_before_next_scan(read_panel, scan_lock, monkeypatch):
    client, _ = read_panel
    lock, waiting = scan_lock
    loop = asyncio.get_running_loop()
    monotonic = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: monotonic() + offset)
    observed = []

    async def store(card):
        assert lock.locked()
        observed.append(card.uid)

    async def next_scan():
        async with lock:
            observed.append("scan")

    monkeypatch.setattr(workspace_read, "live_seen", store)
    async with lock:
        request = asyncio.create_task(client.post(URL, json={"archive_id": 1, "folder": "INBOX"}))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        offset = 15  # Advance beyond the 12s MOVE limit without slowing the suite.
        await asyncio.sleep(0.01)
        assert not request.done() and observed == []
        waiting.clear()
        following = asyncio.create_task(next_scan())
        await asyncio.wait_for(waiting.wait(), timeout=2)
    result = await request
    await following
    assert result.json() == {"is_read": True, "imap": "synced"}
    assert observed == [1, "scan"]


@pytest.mark.asyncio
async def test_read_timeout_is_retryable_and_cannot_apply_later(read_panel, scan_lock, monkeypatch):
    client, sessions = read_panel
    lock, _ = scan_lock
    monkeypatch.setattr(workspace_read, "READ_QUEUE_SECONDS", 0.02)
    store = AsyncMock()
    monkeypatch.setattr(workspace_read, "live_seen", store)
    payload = {"archive_id": 1, "folder": "INBOX"}
    async with lock:
        busy = await client.post(URL, json=payload)
        assert busy.status_code == 503
        assert busy.json()["detail"] == {"code": "read_sync_busy"}
        assert busy.headers["Retry-After"] == "2"
    async with sessions() as db:
        assert not (await db.get(Email, 1)).is_read
    store.assert_not_awaited()
    assert (await client.post(URL, json=payload)).json()["imap"] == "synced"
    store.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_binding_expiring_in_queue_does_not_store(read_panel, scan_lock, monkeypatch):
    client, _ = read_panel
    lock, waiting = scan_lock
    issued = 100_000
    monkeypatch.setattr(workspace_reader, "time", SimpleNamespace(time=lambda: issued))
    binding = issue_read_selector(LiveCard(FOLDER, 9, 2, False))
    store = AsyncMock()
    monkeypatch.setattr(workspace_read, "live_seen", store)
    async with lock:
        request = asyncio.create_task(client.post(URL, json={"read_binding": binding}))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        issued += workspace_reader._TTL
    assert (await request).status_code == 409
    store.assert_not_awaited()
    assert not lock.locked()
