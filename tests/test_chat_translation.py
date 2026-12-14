import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api import archive_assist, chat_translation as tr


@pytest.mark.parametrize("body", [
    "Первый абзац.\r\n\r\n" + "Длинное предложение! " * 120 + "END",
    "交貨訂單".join(["貨" * 800, "🚢" * 350, "尾巴"]),
    ("A" * 601 + "\n") * 7,
    "Первое." + "\r\n" * 1400 + "Последнее.",
])
def test_source_and_joiners_round_trip_with_bounded_utf8_batches(body):
    batches = tr._batches(body)
    assert 1 < len(batches) or len(body.split()) < 4
    assert "".join(piece.text + piece.separator for batch in batches for piece in batch) == body
    assert all(0 < sum(len(piece.text.encode()) for piece in batch) <= tr.BATCH_BYTES for batch in batches)


def _reply(messages, mutate=lambda items: items):
    payload = json.loads(messages[-1]["content"].split("Данные архива:\n", 1)[1])
    return json.dumps({"segments": mutate(payload["segments"])}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_long_translation_reports_progress_releases_db_and_keeps_source_tail(monkeypatch):
    source = "Shipping 甲 " * 2100 + "\n\nLAST-SECTION 90003 / 90004"
    docs = [{"id": 11, "subject": "Original", "text": source},
            {"id": 12, "subject": "Related", "text": "Short context"}]
    open_transaction = True
    async def rollback():
        nonlocal open_transaction
        open_transaction = False

    async def context(db, email_id, action, *, translation_job):
        assert translation_job and email_id == 11 and action.action == "translate"
        return docs, True

    async def complete(messages, *, max_tokens, timeout):
        assert not open_transaction
        assert max_tokens == tr.OUTPUT_TOKENS and timeout > 90
        assert source not in messages[-1]["content"] and "Short context" in messages[-1]["content"]
        return _reply(messages), False

    progress = []
    async def status(label):
        progress.append(label)
    monkeypatch.setattr(archive_assist, "archive_context", context)
    monkeypatch.setattr(archive_assist, "complete", complete)
    result = await tr.translate_selected(SimpleNamespace(rollback=rollback), 11,
                                         archive_assist.Assistance(action="translate"), status)
    assert result["text"] == source and not result["partial"] and result["kind"] == "translate"
    assert len(progress) > 1 and progress[-1] == f"Перевод части {len(progress)} из {len(progress)}"
    assert result["sources"] == [{"id": 11, "subject": "Original"}, {"id": 12, "subject": "Related"}]


@pytest.mark.asyncio
async def test_incomplete_json_or_finish_reason_is_not_a_complete_translation(monkeypatch):
    pieces = [tr.Segment("First", "\n\n"), tr.Segment("Last", "")]
    calls = []
    async def clipped(messages, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return _reply(messages, lambda items: items[:1]), False
        return _reply(messages), False
    monkeypatch.setattr(archive_assist, "complete", clipped)
    assert await tr._translate_batch(pieces, "", {}) == "First\n\nLast"
    assert len(calls) == 3
    async def always_clipped(messages, **kwargs):
        return _reply(messages), True
    monkeypatch.setattr(archive_assist, "complete", always_clipped)
    with pytest.raises(HTTPException) as exc:
        await tr._translate_batch(pieces, "", {})
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_context_reads_complete_selected_over_legacy_limit_and_short_neighbours(monkeypatch, tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from src.db import get_engine, init_db
    from src.db.models import Email

    engine = get_engine("sqlite+aiosqlite:///" + str(tmp_path / "chat.sqlite"))
    try:
        await init_db(engine)
        async with async_sessionmaker(engine)() as db:
            for uid in range(1, 7):
                db.add(Email(id=uid, message_id=f"<{uid}@example.test>", subject=str(uid), sender="a@example.test",
                             raw_archive_path=f"synthetic/{uid}", body_text="x" * 26000 + str(uid)))
            await db.commit()
            async def members(db, selected, action):
                return list(range(1, 7)), False
            monkeypatch.setattr(archive_assist, "member_ids", members)
            ctx, _ = await archive_assist.archive_context(db, 3, archive_assist.Assistance(action="translate"),
                                                         translation_job=True)
            assert [x["id"] for x in ctx] == [2, 3, 4]
            assert ctx[1]["text"] == "x" * 26000 + "3"
            assert len(ctx[0]["text"]) == len(ctx[-1]["text"]) == archive_assist.NEIGHBOUR_EXCERPT
    finally:
        await engine.dispose()
