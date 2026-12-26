"""Only an owner's confirmed lesson may affect later jobs of the same type."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import delete

from src.api import archive_assist, mail_chat, panel_login
from src.config import settings
from src.db import ChatExchange
from src.mail import hermes_learning as learning, hermes_memory as memory
from src.mail.message_marks import owner_key
from test_folder_threading import panel  # noqa: F401
from test_mail_chat import archive, progress  # noqa: F401

SUGGEST = "mail-chat/feedback/suggest"
SAVE = "mail-chat/feedback/save"
STORE = "settings/memory"


@pytest.fixture(autouse=True)
def config(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")


async def source(panel, preset=None, kind="chat"):
    _, sessions = panel
    key = str(uuid4())
    async with sessions.begin() as db:
        db.add(ChatExchange(job_id=key, owner=owner_key(),
                            context=dict(preset=preset, instruction="Original question", folder_path="private-folder"),
                            result=dict(kind=kind, partial=False, text="Sample reply" + "!" * 6000 + "tail-private",
                                        sources=[{"id": 6, "subject": "private-subject"}])))
    return key


@pytest.mark.asyncio
async def test_proposal_needs_explicit_confirmation_and_remains_separate_from_history(panel, monkeypatch):
    http, sessions = panel
    key = await source(panel, "summary")
    complete = AsyncMock(return_value=("Сначала показывай сроки.", False))
    monkeypatch.setattr(archive_assist, "complete", complete)
    body = dict(job_id=key, kind="correction", comment="Где сроки?")
    proposal = await http.post(SUGGEST, json=body)
    assert proposal.status_code == 200 and "no-store" in proposal.headers["cache-control"]
    assert proposal.json() == {"text": "Сначала показывай сроки."}
    sent = json.loads(complete.await_args.args[0][1]["content"])
    assert sent["task"] == "summary" and sent["question"] == "Original question" and sent["partial"]
    assert len(sent["answer"]) == 6000 and "private" not in str(sent)
    assert not (await http.get(STORE)).json()["items"]
    assert not learning._file().exists()
    save = dict(job_id=key, kind="correction", text="Начинай со сроков и ответственных.")
    saved = await http.post(SAVE, json=save)
    assert saved.status_code == 200 and saved.json()["scope"] == "summary"
    assert (await http.post(SAVE, json=save)).status_code == 409
    complete.assert_awaited_once()
    async with sessions.begin() as db:
        await db.execute(delete(ChatExchange))
    assert (await http.post(SAVE, json=save)).status_code == 404
    assert (await http.post(SUGGEST, json=body)).status_code == 404
    current = (await http.get(STORE)).json()
    assert current["items"] == [dict(saved.json(), text=save["text"], source="correction")]
    assert not memory.confirmed_context() and not memory.task_lessons("draft")
    assert memory.task_lessons("summary") == [save["text"]]
    with closing(learning._connect(readonly=True)) as db:
        dump = "\n".join(db.iterdump())
    for private in (key, "Где сроки?", "Sample reply", "Original question", "private-folder"):
        assert private not in dump
    edit = dict(action="edit", id=saved.json()["id"], text="Начинай с даты.", revision=current["revision"])
    changed = await http.put(STORE, json=edit)
    assert changed.status_code == 200 and memory.task_lessons("summary") == [edit["text"]]
    assert (await http.put(STORE, json=edit)).status_code == 409
    remove = dict(action="delete", id=edit["id"], revision=changed.json()["revision"])
    assert (await http.put(STORE, json=remove)).json()["items"] == []
    assert not memory.task_lessons("summary")


@pytest.mark.asyncio
@pytest.mark.parametrize("preset,kind,scope", [(None, "chat", "chat"), ("summary", "chat", "summary"),
                                               (None, "draft", "draft"), ("translate", "translate", "translate")])
async def test_backend_assigns_scope_and_checks_source_owner(panel, monkeypatch, preset, kind, scope):
    http, _ = panel
    key = await source(panel, preset, kind)
    body = dict(kind="success", job_id=key, text="Указывай единицы измерения.")
    with monkeypatch.context() as off:
        off.setattr(settings, "hermes_api_url", "")
        assert (await http.post(SAVE, json=body)).json()["scope"] == scope
    assert memory.task_lessons(scope) == [body["text"]]
    for attr in ("imap_user", "app_auth_username"):
        with monkeypatch.context() as other:
            other.setattr(settings, attr, "other@example.test")
            assert (await http.post(SAVE, json=body)).status_code == 404
            assert not memory.task_lessons(scope)
    for extra in (dict(scope="chat"), dict(text="owner@example.test"), dict(text="password: PRIVATE"),
                  dict(text="long" * 100), dict(text="  "), dict(kind="owner")):
        response = await http.post(SAVE, json=body | extra)
        assert response.status_code == 422 and "PRIVATE" not in response.text
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    for url in (SUGGEST, SAVE):
        assert (await http.post(url, json={})).status_code == 401


@pytest.mark.asyncio
async def test_private_and_failed_requests_cannot_teach(panel, monkeypatch):
    http, _ = panel
    mock = AsyncMock()
    monkeypatch.setattr(archive_assist, "complete", mock)
    for preset in ("note", "title", "overview", "translate_selection"):
        body = dict(kind="success", job_id=await source(panel, preset))
        assert (await http.post(SUGGEST, json=body)).status_code == 404
        assert (await http.post(SAVE, json=dict(body, text="text"))).status_code == 404
    mock.assert_not_awaited()
    body = dict(job_id=await source(panel), kind="success")
    assert (await http.post(SUGGEST, json=dict(body, kind="correction"))).status_code == 422
    for result in [("NONE", False), ("owner@example.test", False), ("cut", True), ("a\nb", False)]:
        mock.return_value = result
        error = await http.post(SUGGEST, json=body)
        assert error.status_code == 502 and "owner@" not in error.text
    assert not memory.read()["items"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["mailbox", "chat", "draft", "summary", "translate"])
async def test_final_prompt_uses_only_rules_for_this_task(archive, monkeypatch, target):
    for scope in memory.SCOPES:
        memory.save_lesson(scope, "success", "fixture " + scope)
    calls = []

    async def complete(messages, **kwargs):
        calls.append(messages)
        if "segments" in messages[0]["content"]:
            payload = json.loads(messages[-1]["content"].split("Данные архива:\n")[1])
            return json.dumps(dict(segments=payload["segments"])), False
        if "context" not in json.loads(messages[-1]["content"]):
            return '{"kind":"chat","queries":["Order"]}', False
        return "OK", False

    monkeypatch.setattr(archive_assist, "complete", complete)
    params = dict(scope="mailbox") if target == "mailbox" else dict(scope="thread", email_id=2)
    if target not in ("chat", "mailbox"):
        params["preset"] = target
    await mail_chat.run_chat(archive, mail_chat.ChatRequest(**params, instruction="Question"), progress)
    expected = "chat" if target == "mailbox" else target
    assert "fixture " not in str(calls[:-1]) and "fixture " not in calls[-1][0]["content"]
    for scope in memory.SCOPES:
        assert ("fixture " + scope in calls[-1][-1]["content"]) == (scope == expected)
    assert archive_assist.LESSON_RULES in calls[-1][0]["content"]


def test_atomic_limit_does_not_consume_profile_capacity(monkeypatch):
    monkeypatch.setattr(memory, "LESSON_LIMIT", 1)
    monkeypatch.setattr(memory, "LIMIT", 1)
    learning._checkpoint(0)

    def try_add(text):
        try:
            return memory.save_lesson("draft", "success", text)
        except memory.InvalidChange:
            return None

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(try_add, ("one", "two"))).count(None) == 1
    memory.save_lesson("summary", "correction", "summary")
    state = memory.read()
    assert state["lesson_limit"] == 1
    memory.update(memory.Change(revision=state["revision"], action="add", text="owner note"))
    assert memory.confirmed_context() == ["owner note"]
