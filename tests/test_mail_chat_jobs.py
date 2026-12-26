import asyncio

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.requests import Request

from src.api import mail_chat_jobs as jobs
from src.api.panel_login import COOKIE
from src.config import settings
from src.db import get_engine, init_db


@pytest_asyncio.fixture(autouse=True)
async def isolated_jobs(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    monkeypatch.setattr(jobs, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield
    finally:
        await engine.dispose()


def browser(token):
    request = Request({"type": "http", "headers": [(b"cookie", f"{COOKIE}={token * 43}".encode())]})
    request.state.panel_cookie_authenticated = True
    return request


@pytest.mark.asyncio
async def test_job_outlives_request_and_is_private_to_browser_session(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    started, release = asyncio.Event(), asyncio.Event()

    async def conversation(db, payload, progress):
        await progress("Сверяю письма")
        started.set()
        await release.wait()
        return {"text": "Test answer", "kind": "chat", "sources": [], "partial": False}

    monkeypatch.setattr(jobs, "run_chat", conversation)
    owner, other = browser("a"), browser("b")
    data = jobs.ChatRequest(scope="mailbox", instruction="Что обсуждали вчера?")
    try:
        created = await jobs.submit(data, owner)
        key = created["id"]
        assert created["status"] == "queued"
        await asyncio.wait_for(started.wait(), 2)
        assert (await jobs.status(key, owner))["progress"] == "Сверяю письма"
        for endpoint in (jobs.status, jobs.cancel):
            with pytest.raises(HTTPException) as error:
                await endpoint(key, other)
            assert error.value.status_code == 404
        assert (await jobs.status(key, owner))["context"]["instruction"] == data.instruction
        release.set()
        await jobs._jobs[key].task
        assert (await jobs.status(key, owner))["result"]["text"] == "Test answer"
        assert (await jobs.status(key, owner))["saved"] is True
        assert (await jobs.cancel(key, owner))["status"] == "done"
        unauthenticated = browser("a")
        unauthenticated.state.panel_cookie_authenticated = False
        with pytest.raises(HTTPException) as error:
            await jobs.status(key, unauthenticated)
        assert error.value.status_code == 403
    finally:
        await jobs.close_jobs()


@pytest.mark.asyncio
async def test_cancel_before_start_and_upstream_failure(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")

    async def fail(db, payload, progress):
        raise HTTPException(503, detail="Провайдер временно недоступен")

    monkeypatch.setattr(jobs, "run_chat", fail)
    owner = browser("a")
    data = jobs.ChatRequest(scope="thread", email_id=1, preset="summary")
    try:
        first = await jobs.submit(data, owner)
        assert first["context"]["preset"] == "summary" and first["context"]["instruction"] == ""
        assert (await jobs.cancel(first["id"], owner))["status"] == "cancelled"
        second = await jobs.submit(data, owner)
        await jobs._jobs[second["id"]].task
        assert (await jobs.status(second["id"], owner))["error"] == "Провайдер временно недоступен"
        assert (await jobs.status(first["id"], owner))["result"] is None
    finally:
        await jobs.close_jobs()
