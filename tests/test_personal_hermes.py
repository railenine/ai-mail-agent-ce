"""Private names and one-off note handoffs never enter normal chat planning."""
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.api import archive_assist, mail_chat


@pytest.mark.asyncio
async def test_selected_note_only_no_planner_or_job_context(monkeypatch):
    note = "Задача\n" + "я" * 15993
    request = mail_chat.ChatRequest(scope="thread", email_id=12, preset="note", note=note)
    assert "note" not in request.model_dump(exclude={"history"})
    assert note not in repr(request)
    complete = AsyncMock(return_value=("Подтвердите дату", False))
    monkeypatch.setattr(archive_assist, "complete", complete)
    result = await mail_chat.run_chat(None, request, AsyncMock())
    complete.assert_awaited_once()
    system, data = complete.await_args.args[0]
    assert system["role"] == "system" and note not in system["content"]
    assert json.loads(data["content"]) == {"note": note}
    assert result == {"text": "Подтвердите дату", "kind": "chat", "sources": [], "partial": False}


@pytest.mark.asyncio
async def test_title_only_uses_original_thread_no_plan(monkeypatch):
    db = AsyncMock()
    source = AsyncMock(return_value=([{"id": 27, "text": "Детали", "subject": "Смета", "from": "author"}], False))
    monkeypatch.setattr(archive_assist, "archive_context", source)
    complete = AsyncMock(return_value=("«Оценка заказа»", False))
    monkeypatch.setattr(archive_assist, "complete", complete)
    request = mail_chat.ChatRequest(scope="thread", email_id=27, thread_anchor=24, folder_path="Orders", preset="title")
    result = await mail_chat.run_chat(db, request, AsyncMock())
    source.assert_awaited_once()
    _, selected, action = source.await_args.args
    assert (selected, action.thread_anchor, action.folder_path) == (27, 24, "Orders")
    assert result["text"] == "Оценка заказа"
    complete.assert_awaited_once()
    _, data = complete.await_args.args[0]
    assert json.loads(data["content"]) == {"messages": [{"subject": "Смета", "text": "Детали"}]}
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    for bad in [("Я" * 161, False), ("Тема", True), ("Тема\nПодробности", False), ("«»", False)]:
        complete.return_value = bad
        with pytest.raises(HTTPException) as exc:
            await mail_chat.run_chat(db, request, AsyncMock())
        assert exc.value.status_code == 502


@pytest.mark.parametrize("data", [
    {"preset": "note"}, {"preset": "note", "note": " "}, {"preset": "note", "note": "a" * 16001},
    {"preset": "title", "note": "private"}, {"instruction": "hello", "note": "private"},
    {"preset": "draft", "note": "private"}, {"preset": "note", "note": "private", "instruction": "hello"},
    {"preset": "title", "history": [{"role": "user", "content": "private"}]},
    {"preset": "note", "note": "private", "history": [{"role": "assistant", "content": "old"}]},
])
def test_personal_actions_cannot_be_combined(data):
    with pytest.raises(ValidationError):
        mail_chat.ChatRequest(scope="thread", email_id=12, **data)


def test_invalid_private_chat_request_does_not_echo_content():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.api import mail_chat_jobs

    app = FastAPI()
    app.include_router(mail_chat_jobs.router)
    with TestClient(app) as client:
        response = client.post("/mail-chat/jobs", json={"scope": "thread", "preset": "note", "note": ["private-note"]})
        assert response.status_code == 422
        assert "private-note" not in response.text
