import asyncio
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256
import io
import json
import httpx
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


async def finished(http, request):
    response = await http.post("mail-chat/jobs", json=request)
    assert response.status_code == 202
    job = jobs._jobs[UUID(response.json()["id"])]
    if job.task:
        await job.task
    return (await http.get("mail-chat/jobs/" + str(job.id))).json()


async def test_preview_identity_consent_and_expiry(catalog, monkeypatch):
    http, sessions, refs, provider = catalog
    files = [refs[1], refs[3]]
    preview = (await http.post("mail-chat/documents/preview", json={"files": files})).json()
    token = preview["preview_id"]
    assert token and preview["expires_in"] == 600
    assert {f["type"] for f in preview["files"]} == {"txt"}
    assert all(f["state"] == "ready" and f["reason"] is None for f in preview["files"])
    data = dict(question(files), preview_id=token)
    for changed in [dict(files=files[::-1]), dict(files=files[:1]), dict(preview_id="f"*32)]:
        assert (await http.post("mail-chat/jobs", json=data | changed)).status_code == 409
    assert (await http.post("mail-chat/jobs", json=data | {"consent": False})).status_code == 422
    http.cookies.set(COOKIE, "b" * 43)
    assert (await http.post("mail-chat/jobs", json=data)).status_code == 409
    assert (await finished(http, question(files)))["status"] == "error"
    http.cookies.set(COOKIE, "a" * 43)
    monkeypatch.setattr(jobs, "PREVIEW_LIFETIME", 0)
    expired = (await http.post("mail-chat/documents/preview", json={"files": files})).json()
    assert (await http.post("mail-chat/jobs", json=dict(data, preview_id=expired["preview_id"]))).status_code == 409
    async with sessions() as db:
        (await db.get(Email, 3)).archive_trashed_at = datetime.now(timezone.utc)
        await db.commit()
    assert (await finished(http, data))["error_code"] == "source_changed"
    provider.assert_not_awaited()


async def test_question_rechecks_exact_rendered_content_and_can_be_retried(catalog, monkeypatch):
    http, _, refs, provider = catalog
    files = [refs[1]]
    token = (await http.post("mail-chat/documents/preview", json={"files": files})).json()["preview_id"]
    data = dict(question(files), preview_id=token)
    with monkeypatch.context() as patch:
        patch.setattr(docs, "_extract", AsyncMock(return_value=dict(text="Changed", partial=False, image=None)))
        assert (await finished(http, data))["status"] == "error"
    provider.assert_not_awaited()
    provider.return_value = (f'126 [#1:{refs[1]["part_id"]}:1]', False)
    job = await finished(http, data)
    assert job["status"] == "done" and token not in json.dumps(job)
    assert job["result"]["outcome"] == "ok" and job["result"]["text"] == "126 [#1]"
    source, = job["result"]["file_sources"]
    assert source["source_ref"] == refs[1]["source_ref"] and source["quote"] == "Total: 126"
    assert source["cited"] and source["location"] == {"line": 1}
    assert token not in str(provider.await_args)


async def test_stop_wins_even_if_provider_ignores_cancellation(catalog):
    http, _, refs, provider = catalog
    files = [refs[1]]
    token = (await http.post("mail-chat/documents/preview", json={"files": files})).json()["preview_id"]
    started = asyncio.Event()

    async def ignores_stop(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "late answer", False

    provider.side_effect = ignores_stop
    submitted = await http.post("mail-chat/jobs", json=dict(question(files), preview_id=token))
    key = submitted.json()["id"]
    await asyncio.wait_for(started.wait(), 6)
    task = jobs._jobs[UUID(key)].task
    assert (await http.delete("mail-chat/jobs/" + key)).json()["status"] == "cancelled"
    await task
    view = (await http.get("mail-chat/jobs/" + key)).json()
    assert view["status"] == "cancelled" and view["result"] is None


async def test_same_name_in_two_messages_and_foreign_part(catalog, tmp_path):
    http, sessions, refs, provider = catalog
    mail = EmailMessage()
    mail.set_content("Not selected")
    mail.add_attachment(b"Total: 7", maintype="text", subtype="plain", filename="order.txt")
    data = mail.as_bytes()
    digest = sha256(data).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    async with sessions() as db:
        row = await db.get(Email, 3)
        row.raw_archive_path = str(path)
        row.attachments_metadata = save_attachment_index(mail, data, tmp_path, 3)
        await db.commit()
    other = next(f for f in (await http.post("file-library", json={})).json()["items"] if f["id"] == 3)
    files = [refs[1], {k: other[k] for k in ("id", "part_id", "source_ref")}]
    token = (await http.post("mail-chat/documents/preview", json={"files": files})).json()["preview_id"]
    provider.return_value = ("126 [#1:0:1], 7 [#3:0:1], bad [#3:999:1], [#1:0:22]", False)
    result = (await finished(http, dict(question(files), preview_id=token)))["result"]
    first, second = result["file_sources"]
    assert first["filename"] == second["filename"] == "order.txt"
    assert first["source_ref"] != second["source_ref"]
    for source, expected in [(first, b"Total: 126"), (second, b"Total: 7")]:
        path = f'archive/{source["id"]}/attachments/{source["part_id"]}'
        opened = await http.get(path, params={"original_sha256": source["original_sha256"]})
        assert opened.status_code == 200 and opened.content == expected
        assert source["original_sha256"] not in str(provider.await_args)
    assert [s["quote"] for s in result["citations"]] == ["Total: 126", "Total: 7"]
    assert result["partial"] and result["text"].count("не подтверждён") == 2
    for citation in result["citations"]:
        assert result["text"][citation["offset"]:].startswith(f'[#{citation["id"]}]')


async def test_image_rejection_is_explicit_and_never_resubmitted_as_text(monkeypatch):
    from fastapi import HTTPException

    calls = []

    def reject(request):
        calls.append(request.method)
        return httpx.Response(415, text="provider-private-error")

    real = httpx.AsyncClient
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(reject), **kw))
    with pytest.raises(HTTPException) as exc:
        await archive_assist.complete([{"role": "user", "content": [{"type": "image_url"}]}])
    assert calls == ["POST"] and exc.value.status_code == 415
    assert "изображен" in exc.value.detail and "private" not in exc.value.detail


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
