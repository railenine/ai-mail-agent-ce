import json
from datetime import datetime, timezone

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import archive_assist
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.db.models import Email
from src.main import app


@pytest_asyncio.fixture
async def panel(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("test-key"))
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def override():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    try:
        await init_db(engine)
        async with sessions.begin() as db:
            for i, subject, body, folder in [(1, "Order A", "Meet Monday", "INBOX"), (2, "Re: Order A", None, "Sent"),
                                             (3, "Private B", "Unrelated content", "INBOX")]:
                db.add(Email(id=i, message_id=f"<{i}@example.test>", subject=subject, sender="sender@example.test",
                             body_text=body, body_html="<p>Changed to Tuesday</p>" if i == 2 else None,
                             imap_identifiers=["<1@example.test>"] if i == 2 else [],
                             raw_archive_path=f"synthetic/{i}.eml", recipients=["recipient@example.test"]))
                await db.flush()
                db.add(ArchivedFolderMembership(email_id=i, folder=folder))
            db.add(Email(id=4, message_id="<4@example.test>", subject="Order A", sender="sender@example.test",
                         imap_identifiers=["<1@example.test>"], body_text="Deleted content",
                         raw_archive_path="synthetic/4.eml", archive_trashed_at=datetime.now(timezone.utc)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers={"Sec-Fetch-Site": "same-origin"}) as client:
            yield client, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["summary", "translate", "draft"])
async def test_assist_targets_visible_originals_only(panel, monkeypatch, action):
    client, _ = panel
    profile = {"name":"Fixture owner","role":"Test product manager"}
    observations = [{"term":"MOQ","process":"procurement"}]
    monkeypatch.setattr(archive_assist, "read_owner_work_profile", lambda: profile)
    monkeypatch.setattr(archive_assist, "learned_work_context", lambda: observations)

    async def complete(messages):
        assert len(messages) == 2 and messages[0]["role"] == "system"
        payload = json.loads(messages[-1]["content"].split("Данные архива:\n")[1])
        assert payload["selected_email_id"] == 2
        assert payload["owner_work_profile"] == profile
        assert payload["observed_terms"] == observations
        assert payload["recurring_work_topics"] == []
        assert "Fixture owner" not in messages[0]["content"]
        assert [(d["id"], d["text"].strip()) for d in payload["messages"]] == [
            (1, "Meet Monday"), (2, "Changed to Tuesday")]
        return "Ответ", False

    monkeypatch.setattr(archive_assist, "complete", complete)
    reply = await client.post("/api/workspace/archive/2/assist", json={"action": action, "instruction": "Кратко"})
    assert reply.status_code == 200 and reply.json() == {
        "text": "Ответ", "sources": [{"id": 1, "subject": "Order A"}, {"id": 2, "subject": "Re: Order A"}],
        "partial": False,
    }
    assert (await client.post("/api/workspace/archive/4/assist", json={"action": action})).status_code == 404


@pytest.mark.asyncio
async def test_flattened_folder_sends_only_visible_member(panel, monkeypatch):
    client, _ = panel
    folder = await client.post("/api/workspace/agent-folders", json={
        "name": "Single messages", "flatten_threads": True,
        "filters": [{"field": "subject", "operator": "contains", "value": "Order"}],
    })
    assert folder.is_success
    action = {"action": "summary", "agent_folder_id": folder.json()["id"], "thread_anchor": 2}

    async def complete(messages):
        context = json.loads(messages[-1]["content"].split("Данные архива:\n")[1])
        assert [row["id"] for row in context["messages"]] == [2]
        return "Summary", False

    monkeypatch.setattr(archive_assist, "complete", complete)
    assert (await client.post("/api/workspace/archive/2/assist", json=action)).status_code == 200
    assert (await client.post("/api/workspace/archive/1/assist", json=action)).status_code == 409
    assert (await client.post("/api/workspace/archive/3/assist", json={
        "action": "summary", "thread_anchor": 2,
    })).status_code == 409


@pytest.mark.asyncio
async def test_long_target_and_boundary(panel):
    client, sessions = panel
    async with sessions.begin() as db:
        await db.execute(update(Email).where(Email.id == 1).values(body_text="x" * (archive_assist.TARGET_BUDGET+1)))
    url = "/api/workspace/archive/1/assist"
    assert (await client.post(url, json={"action": "translate"})).status_code == 422
    assert (await client.post(url, json={"action": "summary", "folder_path": "Sent"})).status_code == 422
    assert (await client.post(url, json={"action": "summary", "model": "external"})).status_code == 422
    assert (await client.post(url, json={"action": "summary"}, headers={"Sec-Fetch-Site":"cross-site"})).status_code == 403


@pytest.mark.asyncio
async def test_no_private_context_when_hermes_disconnected(panel, monkeypatch):
    client, _ = panel
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr(""))
    reply = await client.post("/api/workspace/archive/1/assist", json={"action": "summary"})
    assert reply.status_code == 503

@pytest.mark.asyncio
@pytest.mark.parametrize(("http_status", "response_body", "expected"), [
    (200, {"choices": [{"message": {"content": "Готово"}, "finish_reason": "stop"}]}, 200),
    (200, {"choices": [{"message": {"content": "provider-secret"}, "finish_reason": "error"}]}, 502),
    (200, {}, 502),
    (503, {"error": "provider-secret"}, 503),
])
async def test_gateway_request_uses_native_provider_and_sanitizes_errors(monkeypatch, http_status, response_body, expected):
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fixture-gateway-key"))
    messages = [{"role": "user", "content": "Synthetic input"}]
    original_client = httpx.AsyncClient

    def responder(request):
        assert str(request.url) == "http://hermes.test/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-gateway-key"
        assert json.loads(request.content) == {"messages": messages, "stream": False}
        return httpx.Response(http_status, json=response_body)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: original_client(transport=httpx.MockTransport(responder), **opts))
    if expected == 200:
        assert await archive_assist.complete(messages) == ("Готово", False)
    else:
        with pytest.raises(HTTPException) as error:
            await archive_assist.complete(messages)
        assert error.value.status_code == expected
        assert "provider-secret" not in error.value.detail

@pytest.mark.asyncio
async def test_draft_namespace_is_per_owner_login_and_not_a_credential(panel, monkeypatch):
    import re
    from src.api import panel_login

    client, sessions = panel
    monkeypatch.setattr(panel_login, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("fake-password-for-tests"))
    monkeypatch.setattr(settings, "app_auth_username", "tester")
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    # Use HTTPS so the real secure cookie travels with subsequent requests.
    client.base_url = "https://localhost"
    scopes = []
    for _ in range(2):
        response = await client.post("/login", data={"username":"tester", "password":"fake-password-for-tests", "next":"/"})
        assert response.status_code == 303
        raw = client.cookies.get(panel_login.COOKIE)
        html = (await client.get("/mail/thread/1")).text
        header = html.split('<header class="mast">', 1)[1].split('</header>', 1)[0]
        assert 'method="post" action="/logout"' in header and '>Выйти</button>' in header
        assert '<details' not in header
        scope = re.search(r'<meta name="mail-draft-scope" content="([a-f0-9]{64})">', html).group(1)
        assert raw not in html and panel_login.digest(raw) not in html
        assert scope in (await client.get("/")).text
        scopes.append(scope)
        assert (await client.post("/logout")).status_code == 303
        assert (await client.get("/", headers={"Cookie":panel_login.COOKIE + "=" + scope})).status_code == 401
    assert scopes[0] != scopes[1]
    assert "mail-draft-scope" not in (await client.get("/", auth=("tester","fake-password-for-tests"))).text
