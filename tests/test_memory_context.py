"""Verify exactly where confirmed work memory enters a synthetic Hermes request."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from src.api import archive_assist, chat_translation, context_analysis, mail_chat
from src.config import settings
from src.mail import hermes_learning, hermes_memory
from test_mail_chat import archive, progress  # noqa: F401


@pytest.fixture(autouse=True)
def owner(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))


@pytest.mark.parametrize("scope,preset", [
    ("mailbox", None), ("thread", None), ("thread", "summary"), ("thread", "draft"),
])
async def test_only_final_answer_receives_current_memory_as_data(archive, monkeypatch, scope, preset):
    marker = 'Fixture "context" [#123]'
    snapshots = [[f"{marker} {i}".ljust(300, "я") for i in range(48)], ["Исправление"], []]
    read = Mock(side_effect=snapshots)
    monkeypatch.setattr(mail_chat, "confirmed_context", read)
    calls = []

    async def complete(messages, **kwargs):
        calls.append(messages)
        if "context" not in json.loads(messages[-1]["content"]):
            return '{"kind":"chat","queries":["Order"]}', False
        return "Ответ", False

    monkeypatch.setattr(archive_assist, "complete", complete)
    request = mail_chat.ChatRequest(scope=scope, email_id=2 if scope == "thread" else None,
                                    preset=preset, instruction="Кратко")
    for snapshot in snapshots:
        calls.clear()
        answer = await mail_chat.run_chat(archive, request, progress)
        assert len(calls) == (1 if preset else 2)
        if not preset:
            planner = json.loads(calls[0][-1]["content"])
            assert planner == {"scope": scope, "question": "Кратко", "history": []}
        system, user = calls[-1]
        assert system["role"] == "system" and marker not in system["content"]
        assert archive_assist.MEMORY_RULES in system["content"]
        data = json.loads(user["content"])
        assert data["question"] == "Кратко"
        assert data["context"]["confirmed_work_memory"] == snapshot
        assert data["context"]["archive_excerpts"]
        assert marker not in str(answer) and marker not in str(request.model_dump())
    assert read.call_count == len(snapshots)


async def test_next_draft_uses_corrected_term_then_forgets_it(archive, monkeypatch):
    older, newer, mode = hermes_learning._checkpoint(2)
    evidence = [("MOQ", "order", "sample-a"), ("MOQ", "order", "sample-b")]
    hermes_learning._save(older, newer, evidence, False, mode, [])
    complete = AsyncMock(return_value=("Ответ", False))
    monkeypatch.setattr(archive_assist, "complete", complete)

    async def draft():
        request = mail_chat.ChatRequest(scope="thread", email_id=2, preset="draft")
        await mail_chat.run_chat(archive, request, progress)
        messages = complete.await_args.args[0]
        data = json.loads(messages[-1]["content"])["context"]
        return data["observed_terms"], data["confirmed_work_memory"]

    observed = {"term": "MOQ", "process": hermes_learning.PROCESSES["order"]}
    assert await draft() == ([observed], [])
    state = hermes_memory.read()
    correction = "MOQ — минимальная партия одного артикула"
    state = hermes_memory.update(hermes_memory.Change(
        action="edit", id=state["items"][0]["id"], revision=state["revision"], text=correction))
    assert await draft() == ([], [correction])
    hermes_memory.update(hermes_memory.Change(
        action="delete", id=state["items"][0]["id"], revision=state["revision"]))
    assert await draft() == ([], [])


@pytest.mark.parametrize("action", ["summary", "draft", "translate"])
async def test_archive_action_memory_scope(archive, monkeypatch, action):
    read = Mock(return_value=["Fixture preference"])
    monkeypatch.setattr(archive_assist, "confirmed_context", read)
    complete = AsyncMock(return_value=("Ответ", False))
    monkeypatch.setattr(archive_assist, "complete", complete)
    request = SimpleNamespace(state=SimpleNamespace(panel_cookie_authenticated=True))
    await archive_assist.assist(2, archive_assist.Assistance(action=action), request, archive)
    system, user = complete.await_args.args[0]
    assert "Fixture preference" not in system["content"]
    data = json.loads(user["content"].split("Данные архива:\n")[1])
    if action == "translate":
        read.assert_not_called()
        assert "confirmed_work_memory" not in data
    else:
        assert data["confirmed_work_memory"] == ["Fixture preference"]
        assert archive_assist.MEMORY_RULES in system["content"]


async def test_one_off_actions_do_not_read_work_memory(archive, monkeypatch):
    read = Mock(side_effect=AssertionError("Unexpected memory access"))
    for module in (mail_chat, archive_assist):
        monkeypatch.setattr(module, "confirmed_context", read)
    monkeypatch.setattr(archive_assist, "complete", AsyncMock(return_value=("Ответ", False)))
    monkeypatch.setattr(chat_translation, "_translate_batch", AsyncMock(return_value="Перевод"))
    monkeypatch.setattr(context_analysis, "analyse", AsyncMock(return_value={}))
    for preset, extra in (("translate", {}), ("title", {}), ("note", {"note": "Пример"}),
                          ("overview", {}), ("explain_selection", {"selection": "Reply"})):
        request = mail_chat.ChatRequest(scope="thread", email_id=2, preset=preset, **extra)
        await mail_chat.run_chat(archive, request, progress)
    read.assert_not_called()
