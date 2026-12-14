import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.db.models import Email, Thread
from src.main import app


@pytest_asyncio.fixture
async def mailbox(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        async with sessions() as db:
            thread = Thread(subject="First")
            db.add(thread)
            await db.flush()
            for title in ("First", "Second"):
                email = Email(message_id=title, subject=title, sender=title,
                              body_text=title, thread_id=thread.id)
                db.add(email)
                await db.flush()
                db.add(ArchivedFolderMembership(email_id=email.id, folder="Projects"))
            await db.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"sec-fetch-site": "same-origin"},
        ) as client:
            yield client, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_archive_trash_and_restore_preserve_membership(mailbox):
    client, sessions = mailbox
    base = "/api/emails/"
    assert (await client.post(base + "archive-trash", json={"email_ids": [2**31]})).status_code == 422
    assert (await client.post(base + "archive-trash", json={"email_ids": [1, 999]})).status_code == 404
    detail = await client.get(base + "1")
    assert detail.status_code == 200 and {"category", "importance"}.isdisjoint(detail.json())
    assert (await client.delete(base + "1")).json() == {"id": 1, "deleted": True}
    assert (await client.get(base + "1")).status_code == 404
    listing = (await client.get(base)).json()
    assert [row["id"] for row in listing["emails"]] == [2]
    assert {"category", "importance"}.isdisjoint(listing["emails"][0])
    thread = (await client.get("/api/threads/1")).json()
    assert thread["thread"]["participants"] == ["Second"]
    assert [row["id"] for row in thread["emails"]] == [2]
    selection = {"email_ids": [1, 2, 1]}
    assert (await client.post(base + "archive-trash", json=selection)).json() == {"updated": 1}
    assert (await client.post(base + "archive-trash", json=selection)).json() == {"updated": 0}
    assert (await client.get("/api/threads/")).json() == []
    assert (await client.get("/api/threads/1")).status_code == 404
    assert (await client.post(base + "archive-restore", json=selection)).json() == {"updated": 2}
    assert (await client.post(base + "archive-restore", json=selection)).json() == {"updated": 0}
    assert (await client.get(base)).json()["total"] == 2
    async with sessions() as db:
        memberships = (await db.execute(select(
            ArchivedFolderMembership.email_id, ArchivedFolderMembership.folder,
        ).order_by(ArchivedFolderMembership.email_id))).all()
        assert memberships == [(1, "Projects"), (2, "Projects")]
