import asyncio
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256
import io
import json
from unittest.mock import AsyncMock
from uuid import UUID

from PIL import Image
import pytest
import pytest_asyncio
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from src.api import archive_assist, mail_chat_jobs as jobs, mail_documents as docs
from src.api.panel_login import COOKIE
from src.config import settings
from src.db import ChatExchange, Email
from src.mail.archive import save_attachment_index
from test_folder_threading import panel  # noqa: F401


@pytest_asyncio.fixture
async def catalog(panel, tmp_path, monkeypatch):
    http, sessions = panel
    http.cookies.set(COOKIE, "a" * 43)
    monkeypatch.setattr(jobs, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    provider = AsyncMock(return_value=("126 [#1] [#2] [#999]", False))
    monkeypatch.setattr(archive_assist, "complete", provider)
    stream = io.BytesIO()
    Image.new("RGB", (4, 5), "blue").save(stream, "PNG")
    attachments = [("order.txt", b"Total: 126"), ("sample.png", stream.getvalue()), ("other.txt", b"other")]
    async with sessions() as db:
        for key, (filename, raw) in enumerate(attachments, 1):
            mail = EmailMessage()
            mail.set_content("Not selected")
            mail.add_attachment(raw, maintype="application", subtype="octet-stream", filename=filename)
            data = mail.as_bytes()
            digest = sha256(data).hexdigest()
            path = tmp_path / digest[:2] / (digest + ".eml")
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
            db.add(Email(id=key, sender="sender@example.test", subject="subject " + str(key),
                         message_id=f"<{key}@example.test>", body_text="Not selected",
                         received_at=datetime.now(timezone.utc), raw_archive_path=str(path),
                         attachments_metadata=save_attachment_index(mail, data, tmp_path, key)))
        await db.commit()
    items = (await http.post("file-library", json={})).json()["items"]
    refs = {item["id"]: {k: item[k] for k in ("id", "part_id", "source_ref")} for item in items}
    try:
        yield http, sessions, refs, provider
    finally:
        await jobs.close_jobs()


def question(files):
    return {"scope": "mailbox", "consent": True, "preset": "documents", "files": files, "instruction": "Total?"}


@pytest.mark.asyncio
async def test_manual_preview_then_explicit_question(catalog):
    http, sessions, refs, provider = catalog
    selection = [refs[1], refs[2]]
    preview = await http.post("mail-chat/documents/preview", json={"files": selection})
    assert preview.status_code == 200 and "no-store" in preview.headers["cache-control"]
    files = preview.json()["files"]
    assert files[0]["text"] == "Total: 126" and files[1]["image"].startswith("data:image/jpeg;base64,")
    provider.assert_not_awaited()
    response = await http.post("mail-chat/jobs", json=question(selection))
    assert response.status_code == 202
    job = jobs._jobs[UUID(response.json()["id"])]
    if job.task:
        await job.task
    assert job.status == "done" and job.saved is None
    assert all(field not in job.context for field in ("instruction", "files", "history"))
    assert {s["id"] for s in job.result["sources"]} == {1, 2}
    assert "[#999]" not in job.result["text"] and job.result["partial"]
    sent = json.dumps(provider.await_args.args[0])
    assert "Total: 126" in sent and files[1]["image"] in sent
    assert all(s not in sent for s in ("Not selected", "other.txt", "subject 1", "sender@example.test", "source_ref"))
    async with sessions() as db:
        assert not (await db.scalars(select(ChatExchange))).all()
    http.cookies.set(COOKIE, "b" * 43)
    assert (await http.get(f"mail-chat/jobs/{job.id}")).status_code == 404


@pytest.mark.asyncio
async def test_reject_stale_changed_and_deleted_without_disclosure(catalog):
    http, sessions, refs, provider = catalog
    async with sessions() as db:
        one = await db.get(Email, 1)
        one.archive_trashed_at = datetime.now(timezone.utc)
        two = await db.get(Email, 2)
        two.attachments_metadata = [{"filename": "spoof.txt"}]
        await db.commit()
    refs[3]["source_ref"] = "0"*64
    selection = list(refs.values())
    response = await http.post("mail-chat/documents/preview", json={"files": selection})
    assert all(row["error"] and not row["text"] and not row["image"] for row in response.json()["files"])
    job = jobs._jobs[UUID((await http.post("mail-chat/jobs", json=question(selection))).json()["id"])]
    if job.task:
        await job.task
    assert job.status == "error"
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_bounds_and_malformed_image(catalog, monkeypatch):
    http, sessions, refs, provider = catalog
    async with sessions() as db:
        item = await docs.load_document(db, 2, refs[2]["part_id"], refs[2]["source_ref"],
                                        allow_images=False, remaining=docs.MAX_TOTAL)
        assert item["error"] and not item["image"]
    monkeypatch.setattr(docs, "MAX_TOTAL", 11)
    preview = await http.post("mail-chat/documents/preview", json={"files": [refs[1], refs[2]]})
    a, b = preview.json()["files"]
    assert not a["error"] and b["error"] and not b["image"]
    with pytest.raises(ValueError):
        await docs._extract(".png", b"not an image")
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_parse_and_never_save(catalog, monkeypatch):
    http, sessions, refs, provider = catalog
    ready = asyncio.Event()

    async def hold(*args):
        ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(docs, "_extract", hold)
    job_id = (await http.post("mail-chat/jobs", json=question([refs[1]]))).json()["id"]
    await asyncio.wait_for(ready.wait(), 4)
    assert (await http.delete("mail-chat/jobs/"+job_id)).json()["status"] == "cancelled"
    provider.assert_not_awaited()


def test_private_modes_cannot_be_implicit_mixed_or_reused():
    ref = {"id": 1, "part_id": 0, "source_ref": "a"*64}
    valid = question([ref])
    research = {"scope": "mailbox", "preset": "research", "consent": True, "instruction": "find"}
    for data in (valid, research):
        jobs.ChatRequest(**data)
        for invalid in ({"consent": False}, {"scope": "thread", "email_id": 1}, {"preset": None},
                        {"history": [{"role": "user", "content": "previous"}]}, {"instruction": " "}):
            with pytest.raises(ValidationError):
                jobs.ChatRequest(**(data | invalid))
    for invalid in ([ref]*2, [], None, [ref | {"path": "local"}], [ref | {"id": i} for i in range(1, 6)]):
        with pytest.raises(ValidationError):
            jobs.ChatRequest(**(valid | {"files": invalid}))
    with pytest.raises(ValidationError):
        jobs.ChatRequest(**(research | {"files": [ref]}))
