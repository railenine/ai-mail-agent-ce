"""Synthetic C1 conversations. No network, private profile or live archive."""
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api import archive_assist, context_analysis, mail_chat, mail_chat_jobs, mail_context
from src.db import Email
from test_mail_chat import archive, progress  # noqa: F401


def _mock(monkeypatch, response, limited=False):
    model = AsyncMock(return_value=(response, limited))
    monkeypatch.setattr(archive_assist, "complete", model)
    monkeypatch.setattr(mail_context, "glossary_items", AsyncMock(return_value=[
        dict(term="Reply", meaning="Ответ по заказу"),
        dict(term="ply", meaning="Слишком короткий фрагмент"),
        dict(term="Стойки", meaning="Конфиденциальная терминология"),
    ]))
    return model


def _finding(*quotes):
    return {"text": "Время требует уточнения", "sources": [{"id": uid, "quote": text} for uid, text in quotes]}


@pytest.mark.asyncio
async def test_overview_requires_real_sources_in_same_thread(archive, monkeypatch):
    first, second = (1, "Opening note"), (2, "Reply")
    report = {
        "agreements": [_finding(first), _finding((1, "invented"))],
        "questions": [_finding(second), _finding((3, "Стойки готовы")), _finding()],
        "conflicts": [_finding(first, second), _finding(first, first)],
    }
    model = _mock(monkeypatch, "```json\n" + json.dumps(report) + "\n```")
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, thread_anchor=1, preset="overview")
    result = await mail_chat.run_chat(archive, payload, progress)
    model.assert_awaited_once()
    request = json.loads(model.await_args.args[0][-1]["content"])
    assert [row["id"] for row in request["messages"]] == [1, 2]
    assert request["glossary"] == [dict(term="Reply", meaning="Ответ по заказу")]
    assert result["analysed"] == result["total"] == 2
    assert result["unverified"] == 4 and result["partial"] and result["kind"] == "overview"
    assert all(len(result[k]) == 1 for k in ("agreements", "questions", "conflicts"))
    assert [s["id"] for s in result["conflicts"][0]["sources"]] == [1, 2]
    source = result["agreements"][0]["sources"][0]
    assert source["sender"] == "office@example.test" and source["date"]
    assert source["quote"] == "Opening note"
    assert not archive.in_transaction()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,limited", [
    ("{}", False), ("Похоже, все согласны", False),
    ('{"agreements":[],"questions":[],"conflicts":[]}', True),
    (json.dumps({"agreements": [_finding((2, "Opening note"))], "questions": [], "conflicts": []}), False),
    (json.dumps({"agreements": [_finding((True, "Opening note"))], "questions": [], "conflicts": []}), False),
    (json.dumps({"agreements": [], "questions": [{"text": "[#555]", "sources": [{"id": 2, "quote": "Reply"}]}],
                 "conflicts": []}), False),
])
async def test_no_invented_or_incomplete_digest(archive, monkeypatch, answer, limited):
    _mock(monkeypatch, answer, limited)
    payload = mail_chat.ChatRequest(scope="thread", email_id=1, preset="overview")
    with pytest.raises(HTTPException) as exc:
        await mail_chat.run_chat(archive, payload, progress)
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_size_limits_flag_gaps_and_keep_selected_letter(archive, monkeypatch):
    model = _mock(monkeypatch, '{"agreements":[],"questions":[],"conflicts":[]}')
    monkeypatch.setattr(archive_assist, "member_ids", AsyncMock(return_value=([1, 2, 3, 4], False)))
    monkeypatch.setattr(context_analysis, "MAX_LETTERS", 3)
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, preset="overview")
    result = await mail_chat.run_chat(archive, payload, progress)
    request = json.loads(model.await_args.args[0][-1]["content"])
    assert [row["id"] for row in request["messages"]] == [1, 2, 4]
    assert "Стойки пришли" in request["messages"][2]["text"]
    assert request["partial"] and result["partial"]
    assert result["total"] == 4 and result["analysed"] == 3 and not result["unverified"]


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["translate_selection", "explain_selection"])
async def test_send_only_verified_selection_and_relevant_terms(archive, monkeypatch, preset):
    message = await archive.get(Email, 2)
    message.body_text = "private prefix REPLY private suffix"
    await archive.flush()
    model = _mock(monkeypatch, "Ответ")
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, preset=preset, selection="REPLY")
    assert "REPLY" not in repr(payload) and "selection" not in payload.model_dump(exclude={"history"})
    result = await mail_chat.run_chat(archive, payload, progress)
    assert result == {"text": "Ответ", "kind": preset, "partial": False, "sources": [{"id": 2}]}
    model.assert_awaited_once()
    system, data = model.await_args.args[0]
    assert "REPLY" not in system["content"]
    assert json.loads(data["content"]) == {"selection": "REPLY",
                                           "glossary": [dict(term="Reply", meaning="Ответ по заказу")]}


@pytest.mark.asyncio
async def test_stale_selection_never_goes_to_hermes(archive, monkeypatch):
    model = _mock(monkeypatch, "...")
    for uid, text in [(1, "Reply"), (2, "Opening note"), (3, "Стойки готовы")]:
        payload = mail_chat.ChatRequest(scope="thread", thread_anchor=1, email_id=uid,
                                        preset="explain_selection", selection=text)
        with pytest.raises(HTTPException) as exc:
            await mail_chat.run_chat(archive, payload, progress)
        assert exc.value.status_code == 409
    model.assert_not_awaited()


def test_selection_in_html_table_or_open_quote():
    markup = "<table><tr><td>Артикул</td><td>Цена</td></tr><tr><td>X-1</td><td>54</td></tr></table>"
    assert context_analysis._has_selection(None, markup, "Артикул\tЦена\nX-1\t54")
    assert context_analysis._has_selection("> При\u00adшли\n> 23\xa0шт", None,
                                          "Пришли 23 шт")
    assert not context_analysis._has_selection("", markup, "Стоимость")


@pytest.mark.parametrize("options", [
    {"preset": "overview", "selection": "abc"},
    {"preset": "overview", "history": [{"role": "user", "content": "past"}]},
    {"preset": "translate_selection", "selection": "text", "instruction": "перевести"},
    {"preset": "translate_selection", "selection": "text", "note": "note"},
    {"preset": "explain_selection", "selection": "x"*6001},
    {"preset": "explain_selection", "selection": "  "},
    {"preset": "translate_selection"},
    {"preset": "summary", "selection": "x"},
])
def test_private_selection_requires_a_dedicated_job(options):
    with pytest.raises(ValidationError):
        mail_chat.ChatRequest(scope="thread", email_id=1, **options)


def test_invalid_selection_never_echoed():
    app = FastAPI()
    app.include_router(mail_chat_jobs.router)
    with TestClient(app) as client:
        response = client.post("/mail-chat/jobs", json={"scope": "thread", "email_id": 1, "preset": "overview",
                                                        "selection": "confidential fragment"})
    assert response.status_code == 422 and "confidential" not in response.text


@pytest.mark.asyncio
async def test_existing_translation_is_bound_to_session_message_and_thread(archive, monkeypatch):
    from pydantic import SecretStr
    from test_mail_chat_jobs import browser
    from src.config import settings

    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    model = _mock(monkeypatch, "Разъяснение")
    owner, other = browser("a"), browser("b")
    context = dict(scope="thread", email_id=2, thread_anchor=1)
    original = mail_chat_jobs.ChatJob(mail_chat_jobs._owner(owner), context, status="done",
                                     result={"kind": "translate", "text": "Перевод письма. Закрытое продолжение."})
    data = dict(**context, preset="explain_selection", selection="Перевод письма", selection_job_id=str(original.id))
    try:
        with pytest.raises(HTTPException, match="Переведите"):
            await mail_chat_jobs.submit(mail_chat.ChatRequest(**data), owner)
        mail_chat_jobs._jobs[original.id] = original
        for viewer, changes in [(other, {}), (owner, {"thread_anchor": 2}), (owner, {"email_id": 1}),
                                (owner, {"folder_path": "INBOX"}), (owner, {"selection": "другая фраза"})]:
            with pytest.raises(HTTPException) as exc:
                await mail_chat_jobs.submit(mail_chat.ChatRequest(**(data | changes)), viewer)
            assert exc.value.status_code == 409
        original.status = "cancelled"
        with pytest.raises(HTTPException):
            await mail_chat_jobs.submit(mail_chat.ChatRequest(**data), owner)
        original.status = "done"
        original.result["kind"] = "draft"
        with pytest.raises(HTTPException):
            await mail_chat_jobs.submit(mail_chat.ChatRequest(**data), owner)
        original.result["kind"] = "translate"
        model.assert_not_awaited()

        async def run(db, payload, callback):
            return await mail_chat.run_chat(archive, payload, callback)

        monkeypatch.setattr(mail_chat_jobs, "run_chat", run)
        job = await mail_chat_jobs.submit(mail_chat.ChatRequest(**data), owner)
        assert not {"selection", "selection_job_id"} & job["context"].keys()
        await mail_chat_jobs._jobs[job["id"]].task
        assert (await mail_chat_jobs.status(job["id"], owner))["result"]["text"] == "Разъяснение"
        assert json.loads(model.await_args.args[0][-1]["content"]) == {"selection": "Перевод письма", "glossary": []}
    finally:
        await mail_chat_jobs.close_jobs()


@pytest.mark.asyncio
async def test_changes_must_cite_a_newly_arrived_message(archive, monkeypatch):
    report = {"agreements": [], "questions": [], "conflicts": [],
              "changes": [_finding((1, "Opening note")), _finding((1, "Opening note"), (2, "Reply"))]}
    model = _mock(monkeypatch, json.dumps(report))
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, thread_anchor=1, preset="overview", fresh_ids=[2])
    result = await mail_chat.run_chat(archive, payload, progress)
    assert "fresh_ids" not in payload.model_dump()
    request = json.loads(model.await_args.args[0][-1]["content"])
    assert request["fresh_ids"] == [2]
    assert len(result["changes"]) == 1 and result["unverified"] == 1
    assert [s["id"] for s in result["changes"][0]["sources"]] == [1, 2]
    with pytest.raises(ValidationError):
        mail_chat.ChatRequest(scope="thread", email_id=1, preset="summary", fresh_ids=[1])


@pytest.mark.asyncio
async def test_blank_plain_alternative_uses_html_in_overview(archive):
    message = await archive.get(Email, 2)
    message.body_text = " \r\n\t "
    message.body_html = "<p>Use HTML instead</p>"
    await archive.commit()
    docs, incomplete = await context_analysis._documents(archive, [2], 2, set())
    assert "Use HTML instead" in docs[2]["text"] and not incomplete
