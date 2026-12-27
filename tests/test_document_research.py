"""Synthetic archive and model replies. No external mailbox or provider."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import archive_assist, document_research as research, mail_chat, mail_documents
from src.api.thread_files import source_ref
from src.config import settings
from src.db import Email, get_engine, init_db
from src.mail.archive import save_attachment_index


@pytest_asyncio.fixture
async def archive(monkeypatch, tmp_path):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    try:
        async with sessions() as db:
            yield db
    finally:
        await engine.dispose()


def letter(uid, title, body="", *, names=(), html=None, trashed=False, legacy=False):
    date = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=uid)
    return Email(id=uid, subject=title, body_text=body, body_html=html, received_at=date,
                 message_id=f"<{uid}@example.test>", sender="office@example.test",
                 raw_archive_path=None if legacy else f"fixture/{uid}.eml",
                 attachments_metadata=[{"filename": name, "is_attachment": True} for name in names],
                 archive_trashed_at=date if trashed else None)


def model(monkeypatch, terms, answer="Ответ [#1]", limited=False):
    replies = [(json.dumps({"queries": terms}), False), (answer, limited)]
    calls = AsyncMock(side_effect=replies)
    monkeypatch.setattr(archive_assist, "complete", calls)
    return calls


def loader(monkeypatch, text="Поставка", *, size=100, error=None, partial=False):
    async def load(db, uid, part, ref, *, allow_images, remaining):
        assert not allow_images and ref == source_ref(uid, f"fixture/{uid}.eml")
        assert size <= remaining
        return {"text": text, "error": error, "partial": partial, "size": size,
                "filename": "verified.txt", "image": None}

    calls = AsyncMock(side_effect=load)
    monkeypatch.setattr(mail_documents, "load_document", calls)
    return calls


@pytest.mark.asyncio
async def test_real_csv_to_order_to_delivery_date(archive, tmp_path, monkeypatch):
    source = EmailMessage()
    source.set_content("See table")
    source.add_attachment(b"Item,Order\nSample,PO-8427\n", maintype="text", subtype="csv",
                          filename="Смета_50%.csv")
    raw = source.as_bytes()
    digest = sha256(raw).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir()
    path.write_bytes(raw)
    mail = letter(1, "Project", "See table")
    mail.attachments_metadata = save_attachment_index(source, raw, tmp_path, 1)
    mail.raw_archive_path = str(path)
    archive.add_all([mail, letter(2, "PO-8427", "Shipment TR-5519"),
                     letter(3, "Delivery", html="<p>TR-5519 arrives on Friday.</p>"),
                     letter(4, "PO-8427", "Private trash", trashed=True),
                     letter(5, "TR-5519", "Non-archive letter", legacy=True),
                     letter(6, "Ignore", names=["СметаX505.csv"])])
    await archive.commit()
    calls = model(monkeypatch, ["СМЕТА_50%"], "Доставка в пятницу [#1] [#2] [#3]")
    progress = AsyncMock()
    request = mail_chat.ChatRequest(scope="mailbox", instruction="Когда доставка по таблице Смета_50%?",
                                   preset="research", consent=True)
    result = await mail_chat.run_chat(archive, request, progress)
    assert [s["id"] for s in result["sources"]] == [1, 2, 3]
    assert result["kind"] == "chat" and "пятницу" in result["text"]
    assert not result["warnings"] and not result["partial"]
    assert calls.await_count == 2
    planning, answer = [c.args[0] for c in calls.await_args_list]
    assert json.loads(planning[1]["content"]) == {"question": "Когда доставка по таблице Смета_50%?"}
    assert [m["role"] for m in answer] == ["system", "user"]
    data = json.loads(answer[1]["content"])
    assert set(data) == {"question", "messages", "limits"}
    assert "PO-8427" in data["messages"][0]["documents"][0]["text"]
    assert "Friday" in data["messages"][2]["text"]
    assert str(tmp_path) not in str(calls.await_args_list) and digest not in str(calls.await_args_list)
    assert len([c for c in progress.await_args_list if "из 3" in c.args[0]]) == 3
    assert not (await archive.get(Email, 1)).is_read


async def test_order_and_proposed_date_have_different_verified_sources(archive, tmp_path, monkeypatch):
    source = EmailMessage()
    source.set_content("N-24")
    source.add_attachment(b"Order,Units\nPO-417,240\n", maintype="text", subtype="csv", filename="orders.csv")
    raw = source.as_bytes()
    digest = sha256(raw).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    order = letter(1, "N-24")
    order.raw_archive_path = str(path)
    order.attachments_metadata = save_attachment_index(source, raw, tmp_path, 1)
    archive.add_all([order, letter(2, "PO-417", "Mia proposes dispatch on 16 December."),
                     letter(3, "PO-417", "Confidential trash", trashed=True)])
    await archive.commit()
    calls = model(monkeypatch, ["N-24"], "240 [#1:0:2]. Предложено 16 декабря [#2]. Приёмка не подтверждена.")
    result = await research.research(archive, "Когда отгрузка N-24?", AsyncMock())
    assert result["outcome"] == "ok" and result["coverage"]["passes"] == 2
    assert result["coverage"]["files_read"] == 1
    file, = result["file_sources"]
    assert file["id"] == 1 and file["filename"] == "orders.csv" and file["cited"]
    assert file["location"] == {"record": 2, "line": 2} and file["quote"] == "PO-417\t240"
    assert result["citations"][0]["offset"] == result["text"].index("[#1]")
    assert result["mail_sources"][1]["id"] == 2 and "16 December" in result["mail_sources"][1]["quote"]
    assert "не подтверждена" in result["text"]
    assert "Confidential trash" not in str(calls.await_args_list)


async def test_mail_only_is_not_a_document_answer(archive, monkeypatch):
    archive.add(letter(1, "Budget", "Approved"))
    await archive.commit()
    model(monkeypatch, ["Budget"])
    result = await research.research(archive, "Budget", AsyncMock())
    assert result["outcome"] == "mail_only" and not result["file_sources"]


@pytest.mark.asyncio
async def test_passes_and_document_budget_citations_and_images(archive, monkeypatch):
    names = ["image.png", "legacy.doc", *[f"price{i}.xlsx" for i in range(6)]]
    archive.add_all([letter(1, "Список", names=names), letter(2, "PO-111", "Waybill ID-222"),
                     letter(3, "ID-222", "Shipment ZZ-333"), letter(4, "ZZ-333", "Would need a fourth pass")])
    await archive.commit()
    reads = loader(monkeypatch, "PO-111", partial=True)
    calls = model(monkeypatch, ["список"], "Данные [#1] [#4]", True)
    result = await research.research(archive, "Список", AsyncMock())
    assert {s["id"] for s in result["sources"]} == {1, 2, 3}
    assert [call.args[2] for call in reads.await_args_list] == [2, 3, 4, 5]
    assert "[#1]" in result["text"] and "[#4]" not in result["text"]
    assert "Would need" not in str(calls.await_args_list)
    assert result["partial"] and len(result["warnings"]) >= 4
    assert result["outcome"] == "partial"
    assert {"file_count", "image", "unsupported"} <= set(result["coverage"]["skipped"])


@pytest.mark.asyncio
async def test_maximum_bytes_and_matching_filename_priority(archive, monkeypatch):
    archive.add(letter(1, "Report", names=["misc.tsv", "Report.docx", "Report.pdf"]))
    await archive.commit()
    reads = loader(monkeypatch, size=8 * 1024 * 1024)
    model(monkeypatch, ["report"])
    result = await research.research(archive, "Report", AsyncMock())
    assert [call.args[2] for call in reads.await_args_list] == [1, 2]
    assert [call.kwargs["remaining"] for call in reads.await_args_list] == [16 * 1024 * 1024, 8 * 1024 * 1024]
    assert result["partial"] and "16 МиБ" in str(result["warnings"])


@pytest.mark.asyncio
async def test_corrupt_file_does_not_hide_mail_or_leak_details(archive, monkeypatch):
    archive.add(letter(1, "Report", "x" * 5500 + " Deliver report tomorrow", names=["test.docx"]))
    await archive.commit()
    loader(monkeypatch, "not verified", error="internal details")
    calls = model(monkeypatch, ["deliver"])
    result = await research.research(archive, "Deliver", AsyncMock())
    assert result["partial"] and "недоступны" in str(result["warnings"])
    assert "tomorrow" in str(calls.await_args_list) and "not verified" not in str(calls.await_args_list)
    assert "internal details" not in str(result) + str(calls.await_args_list)


@pytest.mark.asyncio
async def test_recheck_trashed_during_read_before_sending_to_model(archive, monkeypatch):
    archive.add(letter(1, "Report", "Private text", names=["test.txt"]))
    await archive.commit()
    reads = loader(monkeypatch)

    async def remove(*args, **kwargs):
        (await archive.get(Email, 1)).archive_trashed_at = datetime.now(UTC)
        await archive.commit()
        return {"text": "", "error": "removed"}

    reads.side_effect = remove
    calls = model(monkeypatch, ["Report"])
    result = await research.research(archive, "Report", AsyncMock())
    assert calls.await_count == 1 and not result["sources"]
    assert "Private text" not in str(calls.await_args_list) and result["partial"]


@pytest.mark.asyncio
async def test_invalid_planner_falls_back_to_question_without_reading_all_files(archive, monkeypatch):
    archive.add(letter(1, "Invoice", names=["quote.xlsx"]))
    await archive.commit()
    reads = loader(monkeypatch)
    calls = model(monkeypatch, [""])
    result = await research.research(archive, "Destination", AsyncMock())
    assert calls.await_count == 1 and not reads.await_count
    assert result["partial"] and not result["sources"] and "не найдено" in result["text"]
    assert result["outcome"] == "no_matches"


@pytest.mark.asyncio
@pytest.mark.parametrize("queries", [["Private"], ["Budget", "Private"], ["PO-111"]])
async def test_planner_cannot_introduce_queries_absent_from_owner_question(archive, monkeypatch, queries):
    archive.add_all([letter(1, "Budget", "Relevant"),
                     letter(2, "Private PO-111", "This is unrelated", names=["Private.xlsx"])])
    await archive.commit()
    reads = loader(monkeypatch)
    calls = model(monkeypatch, queries)
    result = await research.research(archive, "Budget", AsyncMock())
    assert result["partial"] and [row["id"] for row in result["sources"]] == [1]
    assert not reads.await_count and "This is unrelated" not in str(calls.await_args_list)


@pytest.mark.asyncio
async def test_followups_only_use_a_bounded_set_of_identifiers(archive, monkeypatch):
    archive.add_all([letter(1, "Budget", names=["file.csv"]), letter(2, "Private", "Unrelated"),
                     *[letter(i, f"PO-{i}42", f"Reference {i}") for i in range(3, 10)]])
    await archive.commit()
    reads = loader(monkeypatch, "Search Private. PO-342 PO-442 PO-542 PO-642 PO-742 PO-842 PO-942")
    calls = model(monkeypatch, ["budget"])
    result = await research.research(archive, "Budget", AsyncMock())
    assert result["partial"] and {row["id"] for row in result["sources"]} == {1, 3, 4, 5}
    assert reads.await_count == 1 and calls.await_count == 2
    assert "Unrelated" not in str(calls.await_args_list)


@pytest.mark.asyncio
async def test_bounded_message_count_and_cancellation(archive, monkeypatch):
    archive.add_all(letter(uid, "Report", "PO-1144") for uid in range(1, 25))
    archive.add_all(letter(uid, "PO-1144", "DOC-2233") for uid in range(25, 30))
    archive.add(letter(30, "DOC-2233", names=["final.csv"]))
    await archive.commit()
    reads = loader(monkeypatch)
    model(monkeypatch, ["Report"])
    result = await research.research(archive, "Report", AsyncMock())
    assert result["partial"] and len(result["sources"]) == 16 and reads.await_count == 1
    calls = model(monkeypatch, ["DOC-2233"])
    reads.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await research.research(archive, "DOC-2233", AsyncMock())
    assert calls.await_count == 1
