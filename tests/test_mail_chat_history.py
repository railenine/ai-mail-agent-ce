import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import delete, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import mail_chat_jobs as jobs
from src.api.panel_login import COOKIE
from src.config import settings
from src.db import ChatExchange, Email
from test_mail_chat import archive  # noqa: F401


MAIL = {"scope": "mailbox"}
THREAD = {"scope": "thread", "email_id": 1, "thread_anchor": 1}
REPLY = {"scope": "thread", "email_id": 2, "thread_anchor": 2}
OTHER = {"scope": "thread", "email_id": 3, "thread_anchor": 3}


async def answer(db, payload, report):
    return {"text": "Answer " + payload.instruction, "kind": payload.preset or "chat",
            "partial": False, "sources": [{"id": 1, "subject": "Order", "body": "unused-secret"}],
            "tool_state": "unused-secret"}


@pytest_asyncio.fixture
async def chat(archive, monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(jobs, "AsyncSessionLocal", async_sessionmaker(archive.bind, expire_on_commit=False))
    monkeypatch.setattr(jobs, "run_chat", answer)
    app = FastAPI()

    @app.middleware("http")
    async def session(request, call_next):
        request.state.panel_cookie_authenticated = COOKIE in request.cookies
        return await call_next(request)

    app.include_router(jobs.router)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://fixture/mail-chat/") as client:
            client.cookies.set(COOKIE, "a" * 43)
            yield client
    finally:
        await jobs.close_jobs()


async def ask(chat, target, instruction="Question", **kwargs):
    response = await chat.post("jobs", json={**target, "instruction": instruction, **kwargs})
    assert response.status_code == 202, response.text
    key = response.json()["id"]
    task = jobs._jobs[UUID(key)].task
    if task:
        await task
    return (await chat.get("jobs/" + key)).json()


async def read(chat, target):
    response = await chat.post("history", json=target)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()


@pytest.mark.asyncio
async def test_history_survives_restart_and_anchor_changes(chat, monkeypatch):
    first = await ask(chat, THREAD, history=[{"role": "user", "content": "not-a-stored-turn"}])
    assert first["saved"] is True
    second = await ask(chat, REPLY, "", preset="translate")
    await ask(chat, OTHER, "unrelated")
    await ask(chat, MAIL, "global")
    chat.cookies.set(COOKIE, "b" * 43)
    assert (await chat.get("jobs/" + first["id"])).status_code == 404
    await jobs.close_jobs()
    data = await read(chat, REPLY)
    assert [item["id"] for item in data["items"]] == [first["id"], second["id"]]
    assert data["items"][0]["created_at"].endswith(("Z", "+00:00"))
    assert data == await read(chat, THREAD)
    assert data["items"][0]["result"]["sources"] == [{"id": 1, "subject": "Order"}]
    assert "unused-secret" not in str(data) and "not-a-stored-turn" not in str(data)
    assert "global" not in str(data) and "unrelated" not in str(data)
    assert [t["context"]["instruction"] for t in (await read(chat, MAIL))["items"]] == ["global"]
    with monkeypatch.context() as changes:
        changes.setattr(settings, "imap_user", "other@example.test")
        assert not (await read(chat, THREAD))["items"] and not (await read(chat, MAIL))["items"]
        assert (await chat.post("history/clear", json=MAIL)).json() == {"deleted": 0}
    monkeypatch.setattr(settings, "app_auth_username", "different-owner")
    assert not (await read(chat, MAIL))["items"]


@pytest.mark.asyncio
async def test_clear_only_this_thread_and_revoke_temporary_copies(chat):
    first = await ask(chat, THREAD, preset="draft")
    await ask(chat, REPLY, preset="summary")
    await ask(chat, OTHER)
    await ask(chat, MAIL)
    chat.cookies.set(COOKIE, "b" * 43)
    assert (await chat.post("history/clear", json=REPLY)).json() == {"deleted": 2}
    chat.cookies.set(COOKIE, "a" * 43)
    assert (await chat.get("jobs/" + first["id"])).status_code == 404
    assert (await read(chat, THREAD))["items"] == []
    assert (await chat.post("history/clear", json=MAIL)).json() == {"deleted": 1}
    assert (await read(chat, MAIL))["items"] == []
    assert len((await read(chat, OTHER))["items"]) == 1


@pytest.mark.asyncio
async def test_private_actions_and_failures_stay_out_of_history(chat, monkeypatch, caplog):
    for action in ({"preset":"note", "note":"private"}, {"preset":"title"},
                   {"preset":"explain_selection", "selection":"private"},
                   {"preset":"translate_selection", "selection":"private"}, {"preset":"overview"}):
        result = await ask(chat, THREAD, "", **action)
        assert result["status"] == "done" and result["saved"] is None
    assert not (await read(chat, THREAD))["items"]

    def broken(*args):
        raise RuntimeError("sensitive question")

    monkeypatch.setattr(jobs.history, "exchange", broken)
    job = await ask(chat, MAIL)
    assert job["saved"] is False and job["result"]["text"] == "Answer Question"
    monkeypatch.setattr(jobs, "run_chat", broken)
    assert (await ask(chat, MAIL))["status"] == "error"
    assert "sensitive question" not in caplog.text
    assert not (await read(chat, MAIL))["items"]


@pytest.mark.asyncio
async def test_history_pages_are_disjoint_during_new_arrivals(chat):
    for n in range(26):
        await ask(chat, MAIL, str(n))
    latest = await read(chat, MAIL)
    await ask(chat, MAIL, "next")
    older = await read(chat, {**MAIL, "before":latest["before"]})
    assert len(latest["items"]) == 24 and older["before"] is None
    assert [int(r["context"]["instruction"]) for r in older["items"] + latest["items"]] == list(range(26))


@pytest.mark.asyncio
async def test_authorization_and_invalid_context(chat):
    for method in ("history", "history/clear"):
        for bad in ({}, {**MAIL, "email_id":1}, {**MAIL, "owner":"private"},
                    {"scope":"thread"}, {"scope":"thread", "email_id":1, "folder_path":"INBOX"}):
            res = await chat.post(method, json=bad)
            assert res.status_code == 422 and "private" not in res.text
        assert (await chat.post(method, json={**THREAD, "email_id":3})).status_code == 409
        assert (await chat.post(method, json={**THREAD, "thread_anchor":5})).status_code == 404
    chat.cookies.clear()
    for method in ("history", "history/clear"):
        assert (await chat.post(method, json=MAIL)).status_code == 403


@pytest.mark.asyncio
async def test_running_job_cannot_restore_an_erased_conversation(chat, monkeypatch):
    async def wait(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(jobs, "run_chat", wait)
    key = (await chat.post("jobs", json={**THREAD, "instruction":"Test"})).json()["id"]
    assert (await chat.post("history/clear", json=REPLY)).status_code == 409
    assert (await chat.post("history/clear", json=MAIL)).status_code == 200
    assert (await chat.delete("jobs/" + key)).json()["status"] == "cancelled"
    assert not (await read(chat, THREAD))["items"]


@pytest.mark.asyncio
async def test_history_migration_and_hard_purge(archive, chat):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/a6c881f20ed3_chat_history.py"
    spec = spec_from_file_location("chat_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    def cycle(conn):
        migration.op = Operations(MigrationContext.configure(conn))
        migration.downgrade()
        assert "chat_exchanges" not in inspect(conn).get_table_names()
        migration.upgrade()

    async with archive.bind.begin() as conn:
        await conn.run_sync(cycle)
    assert (await ask(chat, MAIL))["saved"]
    assert (await ask(chat, THREAD))["saved"]
    await archive.execute(delete(Email).where(Email.id == 1))
    await archive.commit()
    assert list(await archive.scalars(select(ChatExchange.email_id))) == [None]
