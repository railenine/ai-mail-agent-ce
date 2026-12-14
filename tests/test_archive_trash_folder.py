from datetime import UTC, datetime
from email.message import EmailMessage
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest

from src.api import panel_login
from src.db import ArchivedFolderMembership, Email
from src.db.archive_models import EmailMailbox
from src.db.reader_models import EmailReaderHeaders
from test_folder_threading import panel  # noqa: F401


@pytest.mark.asyncio
async def test_removed_archive_copy_can_be_read_downloaded_and_restored(panel, tmp_path):
    http, sessions = panel
    mime = EmailMessage()
    mime["Subject"] = "Archived subject"
    mime["To"] = "to@example.test"
    mime["Cc"] = "cc@example.test"
    mime.set_content("Archived body")
    mime.add_attachment(b"attachment data", maintype="application", subtype="octet-stream", filename="report.bin")
    raw = mime.as_bytes()
    digest = sha256(raw).hexdigest()
    original = tmp_path / digest[:2] / (digest + ".eml")
    original.parent.mkdir()
    original.write_bytes(raw)
    async with sessions() as db:
        db.add(Email(id=19, message_id="<trash@example.test>", sender="from@example.test",
                     subject="Archived subject", body_text="Archived body", raw_archive_path=str(original),
                     body_html="<p>Readable</p><script>hiddenScript()</script>",
                     attachments_metadata=[{"filename": "report.bin"}]))
        await db.flush()
        db.add_all([ArchivedFolderMembership(email_id=19, folder=name) for name in ("Filed", "Orders")])
        await db.commit()

    url = "archive/trash/19"
    assert (await http.get(url)).status_code == 404
    assert (await http.post("https://localhost/api/emails/archive-trash", json={"email_ids": [19]})).json()["updated"] == 1
    listing = (await http.get("archive/trash")).json()
    row, = listing["emails"]
    assert row["id"] == 19 and row["preview"] == "Archived body"
    assert row["has_attachments"] and "attachments_metadata" not in row
    response = await http.get(url)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    detail = response.json()
    assert detail["trashed_at"] == row["trashed_at"]
    assert detail["folders"] == ["Filed", "Orders"]
    message = detail["message"]
    assert message["has_attachments"]
    assert message["archive_id"] == 19 and message["body_text"] == row["preview"]
    assert message["subject"] == "Archived subject"
    assert message["to"] == ["to@example.test"] and message["cc"] == ["cc@example.test"]
    assert "Readable" in message["formatted"]["html"] and "hiddenScript" not in message["formatted"]["html"]
    assert message["original_available"] and message["mailbox_locations"] == []
    assert message["uid"] is None and message["unread"]
    part, = message["attachment_downloads"]
    suffix = f"attachments/{part['part_id']}?original_sha256={part['original_sha256']}"
    assert (await http.get(f"{url}/original")).content == raw
    assert (await http.get(f"{url}/{suffix}")).content == b"attachment data"
    assert (await http.get(f"{url}/{suffix.replace(digest, '0' * 64)}")).status_code == 404
    assert (await http.get("archive/19/original")).status_code == 404
    assert (await http.get(f"archive/19/{suffix}")).status_code == 404
    assert (await http.get("archive/linked-thread", params={"email_id": 19})).status_code == 404
    assert (await http.get("https://localhost/api/emails/19")).status_code == 404
    restored = await http.post("https://localhost/api/emails/archive-restore", json={"email_ids": [19]})
    assert restored.json()["updated"] == 1
    for path in (url, f"{url}/original", f"{url}/{suffix}"):
        assert (await http.get(path)).status_code == 404
    assert (await http.get("archive/trash")).json() == {"total": 0, "emails": []}
    assert (await http.get("archive/19/original")).content == raw
    assert (await http.get(f"archive/19/{suffix}")).content == b"attachment data"
    async with sessions() as db:
        assert (await db.get(ArchivedFolderMembership, (19, "Filed"))) is not None
        assert not (await db.get(Email, 19)).is_read


@pytest.mark.asyncio
async def test_database_only_legacy_message_requires_owner_and_preserves_live_flags(panel, monkeypatch):
    http, sessions = panel
    now = datetime.now(UTC)
    async with sessions() as db:
        db.add(Email(id=20, message_id="<legacy@example.test>", sender="from@example.test",
                     subject="Legacy", body_text="Only in database", archive_trashed_at=now))
        await db.flush()
        db.add(EmailReaderHeaders(email_id=20, subject="Legacy", to_addresses=["to@example.test"], cc_addresses=[]))
        db.add(EmailMailbox(id=1, email_id=20, folder="INBOX", uid=5, uid_validity=6, last_seen_at=now))
        await db.commit()

    detail = (await http.get("archive/trash/20")).json()
    assert detail["folders"] == []
    message = detail["message"]
    assert message["body_text"] == "Only in database" and message["to"] == ["to@example.test"]
    assert message["cc"] == [] and message["folder"] is None
    assert not message["original_available"] and message["mailbox_locations"] == []
    async with sessions() as db:
        assert not (await db.get(EmailMailbox, 1)).is_read
        assert not (await db.get(Email, 20)).is_read
    assert (await http.get("archive/trash/20/original")).status_code == 404
    assert (await http.get("archive/trash/21")).status_code == 404
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.get("archive/trash/20")).status_code == 401
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    for path in ("archive/trash/20", "archive/trash/20/original", "archive/trash/20/attachments/1"):
        assert (await http.get(path, auth=("test", "test"))).status_code == 403
    listing = (await http.get("archive/trash", auth=("test", "test"))).json()
    assert "preview" not in listing["emails"][0]
