from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.models import Email, Thread
from src.main import app


@pytest_asyncio.fixture
async def workspace_client(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        async with sessions() as session:
            now = datetime(2026, 11, 22, 12, tzinfo=UTC)
            thread = Thread(subject="Название ветки")
            session.add(thread)
            await session.flush()
            session.add_all([
                Email(message_id="a", thread_id=thread.id, subject="Смета",
                      sender="Анна", body_text="Проверьте БЮДЖЕТ на 100%.",
                      body_html='<img src="https://example.com/pixel">',
                      attachments_metadata=[{"filename": "смета.pdf"}, {"other": True}],
                      received_at=now - timedelta(minutes=2), is_read=False),
                Email(message_id="b", thread_id=thread.id, subject="Re: Смета",
                      sender="Илья", body_text="Новый вариант. " * 80, received_at=now, is_read=True),
                Email(message_id="c", thread_id=thread.id, subject="Старый вариант",
                      sender="Анна", body_text="Архив", received_at=now, is_archived=True),
                Email(message_id="d", sender="Маша", received_at=now - timedelta(minutes=1), is_read=True),
                Email(message_id="e", sender="Саша", received_at=now - timedelta(minutes=1), is_read=True),
            ])
            await session.commit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"sec-fetch-site": "same-origin"},
        ) as client:
            yield client
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_workspace_groups_messages_and_reads_plain_text_without_changes(workspace_client):
    assert 'id="modeBadge"' in (await workspace_client.get("/")).text
    query = "from=bookmark&tag=%2F&tag="
    old = await workspace_client.get(f"/workspace?{query}")
    assert old.status_code == 307 and old.headers["location"] == f"/?{query}"
    result = (await workspace_client.get("/api/workspace/threads")).json()
    summary, *single_messages = result["threads"]
    assert {"category", "importance"}.isdisjoint(summary)
    assert summary["subject"] == "Re: Смета"
    assert summary["sender"] == "Илья"
    assert summary["message_count"] == 2
    assert [row["sender"] for row in summary["attachment_messages"]] == ["Анна"]
    assert all(not row["attachment_messages"] for row in single_messages)
    assert summary["unread"] is True
    assert len(summary["preview"]) == 200
    assert [item["subject"] for item in single_messages] == ["(Без темы)", "(Без темы)"]
    assert all(item["key"].startswith("email-") for item in single_messages)
    assert len({item["key"] for item in single_messages}) == 2

    key = summary["key"]
    messages = (await workspace_client.get(f"/api/workspace/threads/{key}")).json()
    assert [message["sender"] for message in messages] == ["Илья", "Анна"]
    assert [message["subject"] for message in messages] == ["Re: Смета", "Смета"]
    assert [message["thread_subject"] for message in messages] == ["Смета", "Смета"]
    assert messages[1]["attachments"] == ["смета.pdf"]
    assert [row["has_attachments"] for row in messages] == [False, True]
    assert summary["attachment_messages"][0]["archive_id"] == messages[1]["id"]
    assert "body_html" not in messages[1]
    assert messages[1]["formatted"]["html"] == ""
    assert 'src="https://example.com/pixel"' in messages[1]["formatted"]["html_with_media"]
    assert len(messages[0]["body_text"]) > 500
    assert [message["unread"] for message in messages] == [False, True]
    assert (await workspace_client.get(f"/api/emails/{messages[1]['id']}")).json()["is_read"] is False

    created = await workspace_client.post("/api/tasks/", json={
        "email_id": messages[1]["id"], "title": "Проверить смету", "description": "Из ветки",
    })
    assert created.status_code == 200
    assert created.json()["email_id"] == messages[1]["id"]
    assert (await workspace_client.get("/api/tasks/")).json()[0]["title"] == "Проверить смету"

    archived = (await workspace_client.get("/api/workspace/threads", params={"archived": True})).json()
    assert [item["subject"] for item in archived["threads"]] == ["Старый вариант"]
    assert (await workspace_client.get(f"/api/workspace/threads/{key}", params={"archived": True})).json()[0]["body_text"] == "Архив"


@pytest.mark.asyncio
async def test_workspace_search_is_case_insensitive_and_preserves_thread_counts(workspace_client):
    for query in ("бюджет", "100%"):
        response = await workspace_client.get("/api/workspace/threads", params={"q": query, "unread": True})
        threads = response.json()["threads"]
        assert len(threads) == 1
        assert threads[0]["message_count"] == 2

    response = await workspace_client.get("/api/workspace/threads", params={"q": "100_"})
    assert response.json()["threads"] == []
    page = (await workspace_client.get("/api/workspace/threads", params={"limit": 1})).json()
    assert len(page["threads"]) == 1 and page["has_more"]
    page = (await workspace_client.get("/api/workspace/threads", params={"limit": 2, "offset": 1})).json()
    assert len(page["threads"]) == 2 and not page["has_more"]
    assert (await workspace_client.get("/api/workspace/threads/thread-9999999999")).status_code == 404
