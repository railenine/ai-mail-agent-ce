"""Owner-only global file catalog. MIME bytes are read only for explicit verification."""

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.api import file_library, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.mail.archive import save_attachment_index
from test_folder_threading import panel  # noqa: F401

DAY = datetime(2026, 12, 21, 21, tzinfo=UTC)


def archived(key, metadata, when=DAY):
    return Email(id=key, sender="Поставщик <sales_50%@example.test>", subject=f"Supply {key}",
                 received_at=when, message_id=f"<{key}@example.test>", raw_archive_path=f"absent/{key}.eml",
                 body_text="private body", attachments_metadata=metadata)


@pytest.mark.asyncio
async def test_catalog_tracks_verified_slots_without_exposing_bytes_or_marking_read(panel, tmp_path):
    http, sessions = panel
    mail = EmailMessage()
    mail.set_content("private body")
    mail.add_attachment(b"image", maintype="image", subtype="png", filename="logo.png", disposition="inline")
    for body in (b"abc", b"xyz"):
        mail.add_attachment(body, maintype="application", subtype="octet-stream", filename="Прайс.xlsx")
    raw = mail.as_bytes()
    digest = sha256(raw).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    async with sessions() as db:
        email = archived(1, save_attachment_index(mail, raw, tmp_path, 1))
        email.raw_archive_path = str(path)
        db.add(email)
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=1, folder="Закупки", is_read=False))
        db.add(EmailMailbox(email_id=1, folder="INBOX", uid=10, uid_validity=22, last_seen_at=DAY))
        await db.commit()
    response = await http.post("file-library", json={})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert not any(key in response.text for key in ("private body", digest, "path", '"abc"', '"xyz"'))
    items = response.json()["items"]
    assert [(i["id"], i["part_id"], i["kind"]) for i in items] == [(1, 1, "spreadsheet"), (1, 2, "spreadsheet")]
    info = (await http.post("thread-files", json={"archive_ids": [1]})).json()["originals"]["1"]
    for item in items:
        assert item["source_ref"] == info["source_ref"]
        part = info["files"][item["part_id"]]
        assert item["filename"] == part["filename"] == "Прайс.xlsx"
        assert item["size"] == part["size"] == 3
    for folder in ("INBOX", "Закупки"):
        rows = (await http.post("file-library", json={"folder": folder})).json()["items"]
        assert [row["folder"] for row in rows] == [folder, folder]
    async with sessions() as db:
        assert not (await db.get(Email, 1)).is_read
        assert not (await db.get(ArchivedFolderMembership, (1, "Закупки"))).is_read
        # A stale row cannot silently resolve to a different file of identical name and size.
        changed = raw.replace(b"YWJj", b"ZGVm")
        assert changed != raw
        replacement = sha256(changed).hexdigest()
        other = tmp_path / replacement[:2] / (replacement + ".eml")
        other.parent.mkdir(exist_ok=True)
        other.write_bytes(changed)
        (await db.get(Email, 1)).raw_archive_path = str(other)
        await db.commit()
    current = (await http.post("thread-files", json={"archive_ids": [1]})).json()["originals"]["1"]
    assert current["source_ref"] != info["source_ref"]
    assert current["files"][1]["size"] == info["files"][1]["size"]
    assert current["files"][1]["filename"] == info["files"][1]["filename"]
    assert current["files"][1]["digest"] != info["files"][1]["digest"]


@pytest.mark.asyncio
async def test_metadata_only_search_local_days_trash_scope_and_stable_pages(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(file_library, "PAGE_SIZE", 2)
    files = [{"filename": "План_50%.PDF", "path": "/secret"}, {"filename": "site.jpg"}, {"filename": "spec.zip"}]
    async with sessions() as db:
        for i, stamp in enumerate((DAY - timedelta(seconds=1), DAY, DAY, DAY + timedelta(days=1)), 1):
            db.add(archived(i, files, stamp))
        trash = archived(5, files)
        trash.archive_trashed_at = DAY
        db.add_all([trash, archived(6, None), archived(7, {"filename": "invalid"}),
                    archived(8, [None, "bad", {"filename": "logo.jpg", "content_id": "x"}])])
        await db.commit()

    async def find(**query):
        response = await http.post("file-library", json=query)
        assert response.status_code == 200 and "/secret" not in response.text
        return response.json()

    filters = dict(sender="поставщик", q="план_50%", start="2026-12-22", end="2026-12-22",
                   timezone="Europe/Moscow", kind="document")
    result = await find(**filters)
    assert not result["more"]
    assert [row["id"] for row in result["items"]] == [3, 2]
    assert all(datetime.fromisoformat(row["date"]) == DAY for row in result["items"])
    assert not (await find(sender="sales_%"))["items"]
    assert not (await find(q="план_%"))["items"]
    assert not (await find(folder="INBOX"))["items"]
    assert not (await find(archive_ids=[5]))["items"]
    assert len((await find(archive_ids=[1], kind="image"))["items"]) == 1
    assert (await find(archive_ids=[1], kind="other"))["items"][0]["filename"] == "spec.zip"
    all_items = []
    for offset in range(0, 12, 2):
        result = await find(offset=offset)
        assert result["more"] == (offset < 10)
        all_items.extend((item["id"], item["part_id"]) for item in result["items"])
    assert all_items == [(i, n) for i in (4, 3, 2, 1) for n in range(3)]


@pytest.mark.asyncio
async def test_catalog_rejects_invalid_scope_and_non_owner(panel, monkeypatch):
    http, _ = panel
    for query in ({"offset": -1}, {"offset": True}, {"kind": "other2"}, {"archive_ids": []},
                  {"archive_ids": [1] * 5001}, {"q": "\x00"}, {"start": "2026-02-29"},
                  {"end": "2026-01-02", "start": "2026-01-04"}, {"timezone": "Moon/Sun"}):
        assert (await http.post("file-library", json=query)).status_code == 422
    assert (await http.post("file-library", json={}, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    assert (await http.post("file-library", json={}, auth=("user", "test"))).status_code == 403
    assert (await http.post("file-library/explain", json={})).status_code == 401
    assert (await http.post("file-library/explain", json={}, auth=("user", "test"))).status_code == 403


@pytest.mark.asyncio
async def test_explanation_only_accepts_bounded_explicit_differences(panel, monkeypatch):
    from src.api import context_analysis

    http, _ = panel
    ask = AsyncMock(return_value=" Проверить цену ")
    monkeypatch.setattr(context_analysis, "ask_context", ask)
    change = {"sku": "N-24", "field": "Цена (USD)", "status": "changed", "before": "5", "after": "7"}
    url = "file-library/explain"
    for payload in ({"changes": []}, {"changes": [change] * 26}, {"changes": [change], "file": "no"},
                    {"changes": [dict(change, status="ambiguous")]}, {"changes": [dict(change, after="x"*181)]}):
        assert (await http.post(url, json=payload)).status_code == 422
    body = {"changes": [change]}
    assert (await http.post(url, json=body, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    ask.assert_not_awaited()
    result = await http.post(url, json=body)
    assert result.json() == {"text": "Проверить цену"}
    assert "no-store" in result.headers["cache-control"]
    assert ask.await_args.args[2] == body
    ask.return_value = ""
    assert (await http.post(url, json=body)).status_code == 502
