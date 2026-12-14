from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import AgentFolder, EmailMailbox
from src.db.models import Email, Thread
from src.mail.folders import MailboxFolder
from src.main import app


BASE = "/api/workspace"
NOW = datetime(2026, 11, 26, tzinfo=UTC)


def location(folder, uid_validity, uid=7):
    return {"folder": folder, "uid_validity": uid_validity, "uid": uid}


PRIMARY = [location("INBOX", 8), location("INBOX", 9), location("Sent", 3)]


@pytest_asyncio.fixture
async def mailbox_client(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    queries = []

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        async with sessions() as db:
            thread = Thread(subject="Workspace thread")
            db.add(thread)
            await db.flush()

            def email(key, archived=False, assigned_thread=True):
                return Email(
                    message_id=f"<{key}@example.test>", subject=f"Fixture {key}", sender="sender@example.test",
                    thread_id=thread.id if assigned_thread else None, received_at=NOW, is_archived=archived,
                )

            primary = email("primary")
            local_only = email("local-only")
            archived = email("archived", archived=True)
            archived_only = email("archived-only", archived=True)
            other_epoch = email("unrelated", assigned_thread=False)
            folder = AgentFolder(
                name="Synthetic", flatten_threads=True,
                filters=[{"field": "subject", "operator": "contains", "value": "Fixture"}],
            )
            db.add_all([primary, local_only, archived, archived_only, other_epoch, folder])
            await db.flush()
            db.add_all([
                EmailMailbox(email_id=record.id, last_seen_at=NOW, **address)
                for record, address in [
                    (primary, PRIMARY[2]), (primary, PRIMARY[1]), (primary, PRIMARY[0]),
                    (archived, location("Trash", 12, 21)), (other_epoch, location("INBOX", 6)),
                ]
            ])
            await db.commit()

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def record_query(conn, cursor, statement, parameters, context, executemany):
            if "FROM email_mailboxes" in statement:
                queries.append(statement)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            yield client, thread.id, primary.id, local_only.id, archived.id, archived_only.id, folder.id, queries
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_local_and_archived_conversations_resolve_only_returned_email_ids(mailbox_client):
    client, thread, primary, local_only, archived, archived_only, _, queries = mailbox_client
    for is_archived, expected in [
        (False, {primary: PRIMARY, local_only: []}),
        (True, {archived: [location("Trash", 12, 21)], archived_only: []}),
    ]:
        queries.clear()
        response = await client.get(f"{BASE}/threads/thread-{thread}", params={"archived": is_archived})
        assert response.status_code == 200
        assert {item["id"]: item["mailbox_locations"] for item in response.json()} == expected
        assert len(queries) == 1


@pytest.mark.asyncio
async def test_archived_imap_and_agent_folder_detail_expose_exact_locations(monkeypatch, mailbox_client):
    client, _, primary, local_only, _, _, folder, _ = mailbox_client
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)

    @asynccontextmanager
    async def no_live_imap():
        pytest.fail("Archived folder should not open a live IMAP connection")
        yield

    monkeypatch.setattr(workspace, "imap_session", no_live_imap)
    response = await client.get(f"{BASE}/folders/messages", params={"path": "INBOX", "uid_validity": 9, "uids": 7})
    assert response.status_code == 200
    [message] = response.json()["messages"]
    assert (message["archive_id"], message["folder"], message["uid"]) == (primary, "INBOX", 7)
    assert message["mailbox_locations"] == PRIMARY

    for email_id, expected in [(primary, PRIMARY), (local_only, [])]:
        response = await client.get(f"{BASE}/agent-folders/{folder}/threads/{email_id}/messages")
        assert response.status_code == 200
        [message] = response.json()["messages"]
        assert (message["archive_id"], message["mailbox_locations"]) == (email_id, expected)


def fake_live(monkeypatch, archive_enabled=False, epoch=9):
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", archive_enabled)

    class FakeIMAP:
        async def list_folders(self):
            return [MailboxFolder("INBOX", "/", True)]

        async def examine_folder(self, folder):
            return epoch, 2

    @asynccontextmanager
    async def session():
        yield FakeIMAP()

    async def load_thread(client, folder, folders, uids, *, source_validity, fetch_messages):
        assert source_validity == epoch
        assert callable(fetch_messages)
        assert uids == {7, 10}
        return [
            {
                "uid": uid, "sender": "sender@example.test", "received_at": None, "sent_at": None,
                "body_text": "Live body", "formatted": None, "attachments": [], "truncated": False,
                "unread": False, "folder": folder.path, "mailbox_locations": [location(folder.path, source_validity, uid)],
            }
            for uid in (7, 10)
        ], False

    monkeypatch.setattr(workspace, "imap_session", session)
    monkeypatch.setattr(workspace, "load_thread", load_thread)


@pytest.mark.asyncio
async def test_live_matches_exact_tuples_in_bulk_without_claiming_an_archive(monkeypatch, mailbox_client):
    client, _, primary, _, _, _, _, queries = mailbox_client
    fake_live(monkeypatch)
    response = await client.get(f"{BASE}/folders/messages", params={"path": "INBOX", "uid_validity": 9, "uids": "7,10"})
    assert response.status_code == 200
    known, unknown = response.json()["messages"]
    assert (known["image_email_id"], known["archive_id"]) == (primary, None)
    assert known["mailbox_locations"] == [PRIMARY[1], PRIMARY[0], PRIMARY[2]]
    assert unknown["image_email_id"] is None and unknown["mailbox_locations"] == [location("INBOX", 9, 10)]
    assert all(not item["image_identity_unavailable"] for item in (known, unknown))
    assert len(queries) == 1


@pytest.mark.asyncio
async def test_live_unknown_epoch_does_not_inherit_an_old_uid_identity(monkeypatch, mailbox_client):
    client, *_ = mailbox_client
    fake_live(monkeypatch, epoch=10)
    response = await client.get(f"{BASE}/folders/messages", params={"path": "INBOX", "uid_validity": 10, "uids": "7,10"})
    assert response.status_code == 200
    reused = response.json()["messages"][0]
    assert reused["mailbox_locations"] == [location("INBOX", 10)]
    assert reused["image_email_id"] is None and not reused["image_identity_unavailable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_enabled", [False, True])
async def test_live_stays_usable_but_marks_identity_unavailable_when_db_fails(monkeypatch, mailbox_client, archive_enabled):
    client, *_ = mailbox_client
    fake_live(monkeypatch, archive_enabled=archive_enabled)
    rollbacks = []

    class OfflineDatabase:
        async def execute(self, statement):
            raise OperationalError("SELECT", {}, OSError("unavailable"))

        async def rollback(self):
            rollbacks.append(True)

    async def database():
        yield OfflineDatabase()

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    response = await client.get(f"{BASE}/folders/messages", params={"path": "INBOX", "uid_validity": 9, "uids": "7,10"})
    assert response.status_code == 200
    assert len(rollbacks) == 1
    messages = response.json()["messages"]
    assert [item["body_text"] for item in messages] == ["Live body", "Live body"]
    assert [item["mailbox_locations"] for item in messages] == [[location("INBOX", 9, 7)], [location("INBOX", 9, 10)]]
    assert all(item["image_identity_unavailable"] and item["image_email_id"] is None for item in messages)
