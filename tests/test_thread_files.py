"""Only verified, visible archive originals may supply attachment metadata."""

from datetime import UTC, datetime
from email.message import EmailMessage
from hashlib import sha256

from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.api import panel_login
from src.config import settings

from src.db import ArchivedFolderMembership, Email
from src.mail.draft_attachments import add_to_message
from test_compose_api import panel as compose_panel  # noqa: F401
from test_draft_attachments import upload
from test_folder_threading import panel  # noqa: F401


@pytest.mark.asyncio
async def test_files_identify_payloads_not_whole_eml_or_filename(panel, tmp_path):
    http, sessions = panel
    async with sessions() as db:
        for i, contents in enumerate((b"old", b"new", b"old", b"trash", b"corrupt"), 1):
            mail = EmailMessage()
            mail.set_content("Private body " + str(i))
            mail.add_attachment(contents, maintype="text", subtype="csv", filename="price.csv")
            mail.add_attachment(b"a", maintype="image", subtype="png", filename="logo.png", disposition="inline")
            mail.add_attachment(b"b", maintype="image", subtype="png", filename="logo.png")
            data = mail.as_bytes()
            digest = sha256(data).hexdigest()
            path = tmp_path / digest[:2] / (digest + ".eml")
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data if i != 5 else b"changed")
            db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="test@example.test",
                         raw_archive_path=str(path), archive_trashed_at=datetime.now(UTC) if i == 4 else None))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="INBOX", is_read=False))
        await db.commit()
    response = await http.post("thread-files", json={"archive_ids": [1, 2, 3, 4, 5, 6, 1]})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    originals = response.json()["originals"]
    assert set(originals) == {"1", "2", "3"}
    assert "Private body" not in response.text and str(tmp_path) not in response.text
    assert originals["1"]["original_sha256"] != originals["3"]["original_sha256"]
    files = originals["1"]["files"]
    assert files[0] == {"part_id": 0, "filename": "price.csv", "size": 3,
                        "digest": sha256(b"old").hexdigest(), "signature": False}
    assert [part["signature"] for part in files] == [False, True, False]
    assert files == originals["3"]["files"] and files != originals["2"]["files"]
    async with sessions() as db:
        assert not (await db.get(ArchivedFolderMembership, (1, "INBOX"))).is_read


@pytest.mark.asyncio
async def test_files_bound_work_and_require_panel_owner(panel, monkeypatch):
    http, _ = panel
    for ids in ([], [1] * 9, [0], [False], ["1"]):
        assert (await http.post("thread-files", json={"archive_ids": ids})).status_code == 422
    payload = {"archive_ids": [1]}
    assert (await http.post("thread-files", json=payload, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    assert (await http.post("thread-files", json=payload, auth=("user", "test"))).status_code == 403


@pytest.mark.asyncio
async def test_same_name_versions_in_new_draft_are_distinct_after_reload(compose_panel):
    draft = (await compose_panel.http.post("new", json={"request_id": "1382de9b-c15a-4855-8af7-55bf7db3c7db"})).json()
    draft_id = draft["id"]
    for version, payload in enumerate((b"newer", b"older"), 1):
        result = await upload(compose_panel, draft_id, version, name="Прайс.csv", content=payload)
        assert result.status_code == 200
    files = (await compose_panel.http.get(draft_id + "/files")).json()["uploaded_files"]
    assert [f["name"] for f in files] == ["Прайс.csv", "Прайс.csv"]
    assert files[0]["id"] != files[1]["id"]
    async with compose_panel.sessions() as db:
        message = EmailMessage()
        await add_to_message(db, draft_id, message, forwarded_bytes=0)
        assert [f.get_payload(decode=True) for f in message.iter_attachments()] == [b"newer", b"older"]
