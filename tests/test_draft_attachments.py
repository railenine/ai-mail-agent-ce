import asyncio
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from sqlalchemy import func, select

from src.api import panel_login
from src.config import settings
from src.db.draft_attachments import ComposeDraftFile
from src.mail import draft_attachments as files
from src.mail.compose_service import ComposeError
from test_compose_api import open_draft, panel  # noqa: F401


async def upload(panel, draft_id, version, name="таблица #1.txt", content=b"sample", **headers):
    return await panel.http.post(draft_id + "/files", params={"version": version}, content=content, headers={
        "content-type": "application/octet-stream", "x-file-name": quote(name, safe=""), **headers,
    })


@pytest.mark.asyncio
async def test_files_survive_reload_unicode_and_binary_mime_delete_one_and_discard(panel):
    draft = await open_draft(panel, "forward")
    endpoint = draft["id"]
    content = b"\x00\xff\x01\n"
    first = (await upload(panel, endpoint, 1, content=content)).json()
    file = first["uploaded_files"][0]
    assert first["version"] == 2 and file == {"id": file["id"], "name": "таблица #1.txt", "size": len(content)}
    second = (await upload(panel, endpoint, 2, name="empty.bin", content=b"")).json()
    assert second["version"] == 3 and [f["size"] for f in second["uploaded_files"]] == [len(content), 0]
    assert (await panel.http.get(endpoint + "/files")).json() == second
    assert (await panel.http.get(endpoint)).json()["uploaded_files"] == second["uploaded_files"]
    assert (await upload(panel, endpoint, 2)).status_code == 409
    async with panel.sessions() as db:
        message = EmailMessage(policy=policy.SMTP)
        message.set_content("Body")
        await files.add_to_message(db, endpoint, message, forwarded_bytes=5)
        decoded = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
        assert [(part.get_filename(), part.get_payload(decode=True)) for part in decoded.iter_attachments()] == [
            ("таблица #1.txt", content), ("empty.bin", b""),
        ]
    path = endpoint + "/files/" + file["id"]
    assert (await panel.http.delete(path, params={"version": 2})).status_code == 409
    removed = (await panel.http.delete(path, params={"version": 3})).json()
    assert removed == {"version": 4, "uploaded_files": second["uploaded_files"][1:]}
    assert (await panel.http.delete(path, params={"version": 4})).status_code == 404
    assert (await panel.http.delete(endpoint, params={"version": 4})).status_code == 204
    async with panel.sessions() as db:
        assert await db.scalar(select(func.count()).select_from(ComposeDraftFile)) == 0


@pytest.mark.asyncio
async def test_write_limits_names_and_foreign_drafts(panel, monkeypatch):
    draft = await open_draft(panel, "forward")
    endpoint = draft["id"]
    with monkeypatch.context() as limit:
        limit.setattr(files, "MAX_FILE_BYTES", 4)
        limit.setattr(files, "MAX_TOTAL_BYTES", 8)
        assert (await upload(panel, endpoint, 1, content=b"12345")).status_code == 413
        # Five bytes are already selected for forwarding.
        assert (await upload(panel, endpoint, 1, content=b"1234")).status_code == 413
        async def chunks():
            yield b"12"
            yield b"34"
        assert (await upload(panel, endpoint, 1, content=chunks())).status_code == 413
        for bad_name in ("../x.pdf", "a\x00z.pdf", "a\u202eb.pdf", "a\rb.txt"):
            assert (await upload(panel, endpoint, 1, name=bad_name, content=b"")).status_code == 422
        assert (await upload(panel, endpoint, 1, content=b"", **{"x-file-name": "%ff"})).status_code == 422
        created = (await upload(panel, endpoint, 1, content=b"123")).json()
        limit.setattr(files, "MAX_FILES", 1)
        assert (await upload(panel, endpoint, 2, content=b"")).status_code == 413
        with pytest.raises(ComposeError, match="20 МиБ"):
            async with panel.sessions() as db:
                await files.add_to_message(db, endpoint, EmailMessage(), forwarded_bytes=6)
    other = await open_draft(panel, "reply")
    suffix = "/files/" + created["uploaded_files"][0]["id"]
    assert (await panel.http.delete(other["id"] + suffix, params={"version": 1})).status_code == 404
    with monkeypatch.context() as other_owner:
        other_owner.setattr(settings, "app_auth_username", "other-owner")
        assert (await panel.http.get(endpoint + "/files")).status_code == 404
        assert (await upload(panel, endpoint, 2)).status_code == 404
        assert (await panel.http.delete(endpoint + suffix, params={"version": 2})).status_code == 404
    assert (await panel.http.get(endpoint + "/files")).json() == created
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    for method, url in (("GET", endpoint + "/files"), ("POST", endpoint + "/files?version=2"),
                        ("DELETE", endpoint + suffix + "?version=2")):
        assert (await panel.http.request(method, url)).status_code == 401


@pytest.mark.asyncio
async def test_competing_uploads_and_delivery_cleanup(panel):
    draft = await open_draft(panel)
    endpoint = draft["id"]
    results = await asyncio.gather(upload(panel, endpoint, 1), upload(panel, endpoint, 1))
    assert sorted(result.status_code for result in results) == [200, 409]
    state = (await panel.http.get(endpoint + "/files")).json()
    assert len(state["uploaded_files"]) == 1
    from src.api import compose
    panel.deliver.side_effect = [compose.service.DeliveryRejected(), None]
    rejected = (await panel.http.post(endpoint + "/send", json={"version": state["version"]})).json()
    assert rejected["status"] == "draft" and rejected["uploaded_files"] == state["uploaded_files"]
    delivered = (await panel.http.post(endpoint + "/send", json={"version": rejected["version"]})).json()
    assert delivered["status"] == "sent" and delivered["uploaded_files"] == []
    assert (await upload(panel, endpoint, delivered["version"])).status_code == 409
    assert (await panel.http.get(endpoint + "/files")).json()["uploaded_files"] == []


@pytest.mark.asyncio
async def test_forward_budget_changes_only_while_an_uploaded_file_is_present(panel, monkeypatch):
    endpoint = (await open_draft(panel, "forward"))["id"]
    # The fixture has a 5-byte source attachment. Allow its original forwards
    # under the previous policy even when the new upload budget is lower.
    monkeypatch.setattr(files, "MAX_TOTAL_BYTES", 4)
    edit = {"to": ["desk@example.test"], "subject": "Forward", "body": "Attached", "attachment_ids": [2]}
    saved = await panel.http.put(endpoint, json={**edit, "version": 1})
    assert saved.status_code == 200 and saved.json()["attachment_ids"] == [2]
    async with panel.sessions() as db:
        await files.add_to_message(db, endpoint, EmailMessage(), forwarded_bytes=5)

    assert (await upload(panel, endpoint, 2, content=b"")).status_code == 413
    await panel.http.put(endpoint, json={**edit, "version": 2, "attachment_ids": []})
    uploaded = await upload(panel, endpoint, 3, content=b"")
    assert uploaded.status_code == 200
    refused = await panel.http.put(endpoint, json={**edit, "version": 4})
    assert refused.status_code == 413
    async with panel.sessions() as db:
        with pytest.raises(ComposeError):
            await files.add_to_message(db, endpoint, EmailMessage(), forwarded_bytes=5)

    file_id = uploaded.json()["uploaded_files"][0]["id"]
    removed = await panel.http.delete(endpoint + "/files/" + file_id, params={"version": 4})
    assert removed.status_code == 200
    assert (await panel.http.put(endpoint, json={**edit, "version": 5})).status_code == 200
