from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from unittest.mock import AsyncMock

from src.api import panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, ComposeDraft, Email, get_db, get_engine, init_db
from src.mail.archive_workspace import workspace_archive
from src.mail.message_marks import owner_key
from src.db.models import Thread
from src.main import app


@pytest_asyncio.fixture
async def marked_panel(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    async def session():
        async with sessions() as db:
            yield db
    workspace_archive.invalidate()
    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))
    options = dict(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                   headers={"Sec-Fetch-Site":"same-origin"})
    try:
        yield sessions, options
    finally:
        workspace_archive.invalidate()
        await engine.dispose()


@pytest.mark.asyncio
async def test_old_favorite_before_pagination_restore_and_owner_drafts(marked_panel):
    sessions, options = marked_panel
    start = datetime(2026, 1, 1, tzinfo=UTC)
    async with sessions() as db:
        for i in range(60):
            db.add(Email(id=i+1, message_id=f"<test-{i}@test>", sender="test@example.org", subject=f"Subject {i}",
                         raw_archive_path=f"{i}.eml", received_at=start + timedelta(days=i)))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i+1, folder="INBOX"))
        for i, (owner, status) in enumerate([(owner_key(), "draft"), ("other-owner", "draft"), (owner_key(), "sent")]):
            db.add(ComposeDraft(id=f"draft-{i}", owner=owner, lookup_key=str(i), active_key=None if status=="sent" else str(i),
                                source_archive_id=i+1, source={"archive_id": i+1}, subject="", mode="reply", status=status,
                                version=1, to=[], cc=[], bcc=[], body="", attachments=[], attachment_ids=[], updated_at=start))
        await db.commit()
        raw = await db.scalar(text("select is_favorite from emails where id=1"))
        assert raw == 0
    async with httpx.AsyncClient(**options) as http:
        for i in (1, 2, 3):
            assert (await http.patch(f"/api/emails/{i}/favorite", json={"is_favorite": True})).status_code == 200
    async with httpx.AsyncClient(**options) as fresh:
        listed = "/api/workspace/folders/threads"
        params = dict(path="INBOX", archive_first=True)
        regular = (await fresh.get(listed, params=params)).json()
        assert regular["total"] == 60 and regular["has_more"]
        assert all(r["archive_id"] not in (1, 2, 3) for r in regular["threads"])
        filtered = (await fresh.get(listed, params={**params, "favorites_only":True})).json()
        assert filtered["total"] == 3 and not filtered["has_more"]
        assert [(r["archive_id"], r["has_draft"]) for r in filtered["threads"]] == [(3, False), (2, False), (1, True)]
        fav = "/api/workspace/favorites"
        page = (await fresh.get(fav, params={"offset":1, "limit":1})).json()
        assert page["total"] == 3 and page["has_more"] and page["threads"][0]["anchor_id"] == 2
        assert (await fresh.post("/api/emails/archive-trash", json={"email_ids":[1]})).status_code == 200
        assert (await fresh.get(fav)).json()["total"] == 2
        assert (await fresh.post("/api/emails/archive-restore", json={"email_ids":[1]})).status_code == 200
        assert (await fresh.get(fav)).json()["total"] == 3


@pytest.mark.asyncio
async def test_old_local_thread_keeps_two_stars_in_one_row(marked_panel):
    sessions, options = marked_panel
    async with sessions() as db:
        thread = Thread(subject="Legacy")
        db.add(thread)
        await db.flush()
        tid = thread.id
        for i in range(3):
            db.add(Email(message_id=f"<legacy-{i}@test>", thread_id=tid, subject=f"Legacy {i}",
                         sender="old@example.org", is_favorite=i < 2, follow_up="done" if i == 2 else None))
        await db.commit()
    async with httpx.AsyncClient(**options) as http:
        row, = (await http.get("/api/workspace/favorites", params={"q":"Legacy 2"})).json()["threads"]
        assert row["legacy_key"] == f"thread-{tid}" and not row["legacy_archived"]
        assert row["message_count"] == 3 and row["favorite_count"] == 2 and row["follow_up_counts"] == {"done":1}
