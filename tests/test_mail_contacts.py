"""D8. Contact views must remain archive-only, scoped, and non-mutating."""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from src.api import mail_contacts, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailReaderHeaders
from src.mail import context_store
from test_folder_threading import panel  # noqa: F401

DAY = datetime(2026, 12, 21, 12, tzinfo=UTC)
TARGET = {"email": "jin_2@example.test"}


def letter(mid, sender="Owner <me@example.test>", **kwargs):
    return Email(id=mid, message_id=f"t{mid}", received_at=DAY + timedelta(days=mid),
                 raw_archive_path=f"archive/{mid}.eml", sender=sender, subject=f"Subject {mid}", **kwargs)


@pytest.mark.asyncio
async def test_exact_from_to_cc_legacy_no_body_or_substrings(panel):
    http, sessions = panel
    async with sessions() as db:
        db.add_all([
            letter(1, "Jin Lee <JIN_2@EXAMPLE.TEST>", body_text="Private text\n--\nCompany: ООО «Тест»",
                   follow_up="in_progress"),
            letter(2, recipients=['"Green, Charles" <other@example.test>, jin_2@example.test']),
            letter(3, recipients=["jin_2@example.test"]),
            letter(4, "notjin_2@example.test", recipients=["jin_2@example.test.invalid"]),
            letter(5, '"jin_2@example.test" <jinA2@example.test>', body_text="jin_2@example.test"),
            letter(6, "jin_2@example.test", archive_trashed_at=DAY),
            letter(7, body_text="С уважением,\nДолжность: НЕ этот абонент"),
        ])
        await db.flush()
        db.add_all([EmailReaderHeaders(email_id=3, to_addresses=[], cc_addresses=[]),
                    EmailReaderHeaders(email_id=7, to_addresses=[], cc_addresses=["Jin_2@example.test"],
                                       subject="From header"),
                    ArchivedFolderMembership(email_id=1, folder="Закупки", is_read=False)])
        await db.commit()
    result = await http.post("contacts/detail", json=TARGET)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    card = result.json()
    assert [row["id"] for row in card["messages"]] == [7, 2, 1]
    assert card["messages"][0]["subject"] == "From header"
    assert card["last_contact"] == card["messages"][0]["date"]
    assert card["messages"][-1]["folder"] == "Закупки"
    assert card["messages"][-1]["status"] == "in_progress"
    assert card["name"] == "Jin Lee" and card["company"] == ""
    assert card["suggestion"]["id"] == 1
    assert card["suggestion"]["company"] == "ООО «Тест»"
    assert not any(v in result.text for v in ("Private text", "archive/", ".eml", "НЕ этот"))
    async with sessions() as db:
        assert not (await db.get(Email, 1)).is_read


@pytest.mark.asyncio
async def test_contact_directory_search_and_trash_invalidation(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        db.add_all([letter(1, "Олег <ivan@example.test>"), letter(2, "one@example.test"),
                    letter(3, "ONE@example.test"), letter(4, "trash@example.test", archive_trashed_at=DAY)])
        await db.commit()
    response = await http.post("contacts/search", json={})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert [item["email"].lower() for item in response.json()["items"]] == ["one@example.test", "ivan@example.test"]
    for q in ["оЛе", "ivan"]:
        assert (await http.post("contacts/search", json={"q": q})).json()["items"] == [
            {"name": "Олег", "email": "ivan@example.test"}]
    async with sessions() as db:
        (await db.get(Email, 1)).archive_trashed_at = DAY
        await db.commit()
    assert (await http.post("contacts/search", json={"q": "ivan"})).json()["items"] == []
    assert (await http.post("contacts/detail", json={"email": "ivan@example.test"})).status_code == 404
    monkeypatch.setattr(mail_contacts, "LIMIT", 1)
    card = (await http.post("contacts/detail", json={"email": "one@example.test"})).json()
    assert card["partial"] and [row["id"] for row in card["messages"]] == [3]


@pytest.mark.asyncio
async def test_owner_confirmed_fields_only_conflicts_and_isolation(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        db.add_all([
            letter(1, TARGET["email"], body_html="<p>Order details</p><p>Best regards,</p><p>Manager</p>"
                   "<p>Example Ltd.</p><p>UTC+8</p><blockquote>Company: Not me</blockquote>"),
            letter(2, TARGET["email"], body_text="On Wed, Jan 7, 2026 someone wrote:\n--\nCompany: Wrong"),
            letter(3, "other@example.test"),
        ])
        await db.commit()

    async def detail():
        return (await http.post("contacts/detail", json=TARGET)).json()

    initial = await detail()
    assert not any(initial[field] for field in ("company", "role", "timezone"))
    hint = initial["suggestion"]
    assert hint["id"] == 1 and hint["role"] == "Manager" and hint["company"] == "Example Ltd."
    assert hint["timezone"] == "UTC+8" and "Order" not in hint["quote"]
    changes = {**TARGET, "version": initial["version"], "company": hint["company"],
               "role": "Purchasing Manager", "timezone": "Asia/Shanghai"}
    assert (await http.post("contacts/save", json=dict(changes, email="other@example.test"))).status_code == 409
    updated = (await http.post("contacts/save", json=changes)).json()
    assert updated["role"] == "Purchasing Manager" and updated["timezone"] == changes["timezone"]
    assert updated["version"] != initial["version"]
    assert (await http.post("contacts/save", json=changes)).status_code == 409
    assert (await detail()) == updated
    assert context_store.glossary()[1] == '{"items":[]}'
    monkeypatch.setattr(settings, "imap_user", "another@example.test")
    assert (await detail())["role"] == ""
    assert (await http.post("contacts/save", json=dict(changes, version=updated["version"]))).status_code == 409


@pytest.mark.asyncio
async def test_contact_security_and_validation(panel, monkeypatch):
    http, _ = panel
    for email in ("", "not-mail", "bad\n@example.test", "a@example.test,b@example.test"):
        assert (await http.post("contacts/detail", json={"email": email})).status_code == 422
    body = {**TARGET, "version": "0", "role": "", "company": "", "timezone": ""}
    for kw in ({"timezone": "UTC\n+9"}, {"company": "c" * 161}, {"extra": True}):
        assert (await http.post("contacts/save", json=dict(body, **kw))).status_code == 422
    assert (await http.post("contacts/save", json=body)).status_code == 404
    attempts = [("contacts/search", {}), ("contacts/detail", TARGET), ("contacts/save", body)]
    for path, payload in attempts:
        assert (await http.post(path, json=payload, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    for path, payload in attempts:
        assert (await http.post(path, json=payload)).status_code == 401


@pytest.mark.asyncio
async def test_removed_source_cannot_confirm_profile(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        db.add(letter(1, TARGET["email"], body_text="--\nCompany: Test"))
        await db.commit()
    initial = (await http.post("contacts/detail", json=TARGET)).json()

    async def lose_source(db, ids):
        return {}, {}

    monkeypatch.setattr(mail_contacts, "message_read_locations", lose_source)
    body = {**TARGET, "version": initial["version"], "role": "", "company": "Test", "timezone": ""}
    assert (await http.post("contacts/save", json=body)).status_code == 409
    _, profile = mail_contacts.contact_store.profile(TARGET["email"])
    assert profile["company"] == ""
