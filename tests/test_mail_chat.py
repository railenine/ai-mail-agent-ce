import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import archive_assist, mail_chat
from src.db import ArchivedFolderMembership, Email, get_engine, init_db


@pytest_asyncio.fixture
async def archive():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    now = datetime.now(timezone.utc)
    async with sessions.begin() as db:
        for uid, title, body, markup, folder in [
            (1, "Order A", "Opening note", None, "INBOX"),
            (2, "Re: Order A", "Reply", None, "Sent"),
            (3, "Unrelated", "x" * 10000 + " Стойки готовы", None, "Vendors"),
            (4, "Old PDF", None, "<div>Стойки пришли</div>", "Archive"),
            (5, "Стойки", "Trashed", None, "Deleted"),
            (6, "Стойки", "Not stored", None, "INBOX"),
        ]:
            db.add(Email(id=uid, subject=title, message_id=f"<{uid}@example.test>", sender="office@example.test",
                         recipients=[], body_text=body, body_html=markup, received_at=now + timedelta(seconds=uid),
                         raw_archive_path=f"synthetic/{uid}.eml" if uid != 6 else None,
                         archive_trashed_at=now if uid == 5 else None,
                         imap_identifiers=["<1@example.test>"] if uid == 2 else []))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=uid, folder=folder))
    try:
        async with sessions() as db:
            yield db
    finally:
        await engine.dispose()


async def progress(_):
    pass


def responses(monkeypatch, plan, capture):
    calls = []

    async def complete(messages, **options):
        calls.append(messages)
        if len(calls) == 1:
            return json.dumps(plan, ensure_ascii=False), False
        capture(messages, json.loads(messages[-1]["content"])["context"])
        return "Ответ [#2]", False

    monkeypatch.setattr(archive_assist, "complete", complete)
    monkeypatch.setattr(mail_chat, "read_owner_work_profile", lambda: {})
    monkeypatch.setattr(mail_chat, "learned_work_context", lambda: [])
    return calls


@pytest.mark.asyncio
async def test_mailbox_free_question_brings_matching_originals_and_past_turns(archive, monkeypatch):
    def check(messages, context):
        assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
        rows = {r["id"]: r for r in context["archive_excerpts"]}
        assert set(rows) == {3, 4}
        assert "Стойки готовы" in rows[3]["text"] and "Стойки пришли" in rows[4]["text"]
        assert context["scope"] == "mailbox" and context["selected_email_id"] is None

    responses(monkeypatch, {"kind": "chat", "queries": ["СТОЙКИ"]}, check)
    payload = mail_chat.ChatRequest(scope="mailbox", instruction="Что изменилось по ним?", history=[
        {"role": "user", "content": "Ищу стойки"}, {"role": "assistant", "content": "Уточнить сроки?"}])
    answer = await mail_chat.run_chat(archive, payload, progress)
    assert {s["id"] for s in answer["sources"]} == {3, 4} and answer["partial"]


@pytest.mark.asyncio
async def test_thread_cannot_fetch_other_threads_or_mailbox_sources(archive, monkeypatch):
    def check(messages, context):
        assert {d["id"] for d in context["archive_excerpts"]} == {1, 2}
        assert context["search_terms"] == []

    responses(monkeypatch, {"kind": "draft", "source_ids": [3], "recent": True, "queries": ["Стойки"]}, check)
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, instruction="Предложи ответ")
    answer = await mail_chat.run_chat(archive, payload, progress)
    assert answer["kind"] == "draft"


@pytest.mark.asyncio
@pytest.mark.parametrize("preset,kind,goal,extra", [
    ("summary", "chat", "сводку всей ветки", ""),
    ("draft", "draft", "текст ответа", "Подтверди срок без цены"),
])
async def test_selected_action_skips_planner_and_keeps_context(archive, monkeypatch, preset, kind, goal, extra):
    async def direct(messages, **options):
        assert goal in messages[0]["content"]
        assert messages[1]["content"] == "Предпочитаю кратко"
        request = json.loads(messages[-1]["content"])
        assert request["question"] == extra
        assert request["context"]["selected_email_id"] == 2
        return "Ответ", False

    monkeypatch.setattr(archive_assist, "complete", direct)
    monkeypatch.setattr(mail_chat, "read_owner_work_profile", lambda: {})
    monkeypatch.setattr(mail_chat, "learned_work_context", lambda: [])
    payload = mail_chat.ChatRequest(scope="thread", email_id=2, preset=preset, instruction=extra,
                                    history=[{"role": "user", "content": "Предпочитаю кратко"}])
    answer = await mail_chat.run_chat(archive, payload, progress)
    assert answer["kind"] == kind and {s["id"] for s in answer["sources"]} == {1, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["", "На китайский"])
async def test_translation_button_uses_selected_text_and_neighbours(archive, monkeypatch, extra):
    from src.api import chat_translation

    async def translate(pieces, instruction, context):
        assert instruction == extra
        assert [p.text for p in pieces] == ["Reply"]
        assert any("Opening note" in item["excerpt"] for item in context["neighbours"])
        return "Перевод"

    monkeypatch.setattr(chat_translation, "_translate_batch", translate)
    request = mail_chat.ChatRequest(scope="thread", email_id=2, preset="translate", instruction=extra)
    answer = await mail_chat.run_chat(archive, request, progress)
    assert answer["text"] == "Перевод" and answer["kind"] == "translate"


@pytest.mark.parametrize("data", [
    {"scope": "thread", "email_id": 1, "instruction": "  "},
    {"scope": "mailbox", "preset": "summary", "instruction": "Сегодня"},
    {"scope": "thread", "preset": "translate"},
    {"scope": "thread", "email_id": 1, "preset": "send"},
])
def test_reject_ambiguous_chat_actions(data):
    with pytest.raises(ValidationError):
        mail_chat.ChatRequest(**data)


@pytest.mark.asyncio
async def test_translate_followup_keeps_selected_message_and_language(archive, monkeypatch):
    from src.api import chat_translation

    calls = responses(monkeypatch, {"kind": "translate", "translation_language": "испанский"}, None)

    async def translate(db, uid, action, callback):
        assert db is archive and uid == 2 and action.thread_anchor == 1
        assert action.action == "translate" and "испанский" in action.instruction
        await callback("Перевожу")
        return {"text": "El mensaje", "kind": "translate", "sources": [{"id": uid, "subject": "Original"}],
                "partial": False}

    monkeypatch.setattr(chat_translation, "translate_selected", translate)
    req = mail_chat.ChatRequest(scope="thread", email_id=2, thread_anchor=1, instruction="Теперь целиком",
                                history=[{"role": "user", "content": "Переведи на испанский"}])
    assert (await mail_chat.run_chat(archive, req, progress))["kind"] == "translate"
    assert len(calls) == 1 and "испанский" in calls[0][-1]["content"]


@pytest.mark.asyncio
async def test_mailbox_recent_and_explicit_references(archive):
    payload = mail_chat.ChatRequest(scope="mailbox", instruction="Объясни [#4]")
    rows, _ = await mail_chat._mailbox_documents(archive, payload, [], mail_chat.Plan(source_ids=[4, 3]))
    assert [row["id"] for row in rows] == [4]
    rows, _ = await mail_chat._mailbox_documents(archive, payload, [], mail_chat.Plan(recent=True))
    assert [row["id"] for row in rows] == [4, 3, 2, 1]


@pytest.mark.parametrize("data", [
    {"scope": "thread"}, {"scope": "mailbox", "email_id": 1},
    {"scope": "thread", "email_id": 1, "folder_path": "INBOX"},
    {"scope": "mailbox", "history": [{"role": "system", "content": "test"}]},
    {"scope": "mailbox", "history": [{"role": "user", "content": "hi"}] * 13},
])
def test_scope_and_history_validation(data):
    with pytest.raises(ValidationError):
        mail_chat.ChatRequest(instruction="Вопрос", **data)
