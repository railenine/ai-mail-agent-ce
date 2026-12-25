import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select

from src.api import panel_login
from src.api import smart_filing as filing_api
from src.api.filing_filters import FilingRule
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.db.archive_models import ImapFilingReceipt
from src.mail import smart_filing
from src.mail.archive import archive_status
from src.mail.archive_workspace import FolderCoverage, account, workspace_archive
from src.mail.filing_filters import first_filing_match
from src.mail.folders import parse_folders
from src.mail.message_marks import account_key
from src.main import app
from test_filing_filters import imap, panel, rule  # noqa: F401


ORIGINAL = rule("Priority supplier", "Nested/Invoices", "VIP-773")
SUGGESTED = rule("Freight invoices", "Billing", "FREIGHT-771")
PATH = {"path": "INBOX"}
PROPOSE = "smart-filing/propose"
PREVIEW = "smart-filing/preview"
CONFIRM = "smart-filing/confirm"
FOLDERS = [b'() "/" INBOX', b'() "/" Billing', b'() "/" Nested/Invoices', b'(\\Sent) "/" Sent']


async def letter(db, uid, subject, *folders, day=0):
    date = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)
    db.add(Email(id=uid, subject=subject, sender="buyer@example.test", recipients=[],
                 message_id=f"<fixture-{uid}@example.test>", raw_archive_path=f"{uid}.eml", received_at=date))
    await db.flush()
    for path in folders:
        db.add(EmailMailbox(email_id=uid, folder=path, uid=uid, uid_validity=52, last_seen_at=date))
        db.add(ArchivedFolderMembership(email_id=uid, folder=path, last_live_epoch=52))


async def publish(db):
    folders = parse_folders(FOLDERS)
    coverage = {}
    for folder in folders:
        uids = await db.scalars(select(EmailMailbox.uid).where(EmailMailbox.folder == folder.path))
        coverage[folder.path] = FolderCoverage.from_unread_flags(52, ((uid, True) for uid in uids))
    await workspace_archive.publish(db, account(db, settings.mail_storage_path), workspace_archive.generation,
                                    folders, True, coverage, membership_changed=True)


@pytest_asyncio.fixture
async def smart_panel(panel, imap, monkeypatch):
    http, sessions = panel
    imap.move_folder_listing.return_value = FOLDERS
    wakeup = asyncio.Event()
    monkeypatch.setattr(app.state, "archive_wakeup", wakeup, raising=False)
    monkeypatch.setitem(archive_status, "state", "ready")
    old = await http.put("filing-filters", json={"revision": 0, "rules": [ORIGINAL]})
    assert old.status_code == 200, old.text
    wakeup.clear()
    async with sessions() as db:
        await letter(db, 1, "FREIGHT-771 dispatch", "INBOX")
        await letter(db, 2, "FREIGHT-771 delivery receipt", "Nested/Invoices", day=2)
        await letter(db, 3, "VIP-773 FREIGHT-771", "Nested/Invoices")
        await letter(db, 4, "FREIGHT-771 archive only")
        db.add(ArchivedFolderMembership(email_id=4, folder="INBOX"))
        await letter(db, 5, "FREIGHT-771 sent copy", "Sent")
        await letter(db, 6, "FREIGHT-771 ambiguous", "INBOX", "Nested/Invoices")
        await letter(db, 7, "FREIGHT-771 already filed", "Billing")
        await letter(db, 8, "VIP-773 FREIGHT-771 pending prior rule", "INBOX")
        await letter(db, 9, "VIP-773 returned manually", "INBOX")
        db.add(ImapFilingReceipt(account=account_key(), email_id=9, revision=1, state="confirmed"))
        await db.commit()
        await publish(db)
    model = AsyncMock(return_value=[(FilingRule.model_validate(SUGGESTED), "A recurring freight reference.")])
    monkeypatch.setattr(smart_filing, "suggest_rules", model)
    return http, sessions, wakeup, model


def confirmation(preview):
    return {**PATH, "rules": [item["rule"] for item in preview["rules"]], "token": preview["token"]}


@pytest.mark.asyncio
async def test_exact_filing_preview_then_explicit_save_and_new_arrival(smart_panel, imap):
    http, sessions, wakeup, model = smart_panel
    async with sessions() as db:
        # An old match must still be included beyond the legacy 100-message preview.
        for uid in range(10, 112):
            await letter(db, uid, "Unrelated note", "INBOX", day=8)
        await db.commit()
        await publish(db)
    response = await http.post(PROPOSE, json=PATH)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["token"] and preview["rules"][0]["reason"]
    assert preview["rules"][0]["rule"] == SUGGESTED
    assert {(item["archive_id"], item["source"], item["destination"], item["rule_name"])
            for item in preview["messages"]} == {(1, "INBOX", "Billing", SUGGESTED["name"]),
                                                (2, "Nested/Invoices", "Billing", SUGGESTED["name"]),
                                                (8, "INBOX", "Nested/Invoices", ORIGINAL["name"])}
    assert all(item["subject"] and item["sender"] and item["received_at"] for item in preview["messages"])
    assert (await http.get("filing-filters")).json()["rules"] == [ORIGINAL]
    assert not wakeup.is_set()
    imap.move_message.assert_not_awaited()

    payload = confirmation(preview)
    saved = await http.post(CONFIRM, json=payload)
    assert saved.status_code == 200, saved.text
    assert saved.json()["saved"] == 1 and saved.json()["queued"] == 3 and saved.json()["revision"] == 2
    assert wakeup.is_set()
    rules = (await http.get("filing-filters")).json()["rules"]
    assert rules == [ORIGINAL, SUGGESTED]
    async with sessions() as db:
        receipt = await db.get(ImapFilingReceipt, (account_key(), 9))
        assert receipt.revision == 2 and receipt.state == "confirmed"
        await letter(db, 112, "New FREIGHT-771 estimate", "INBOX", day=9)
        await db.commit()
        assert await first_filing_match(db, 3, rules) == (ORIGINAL, False)
        assert await first_filing_match(db, 112, rules) == (SUGGESTED, False)
    assert (await http.post(CONFIRM, json=payload)).status_code == 409
    imap.move_message.assert_not_awaited()
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_edit_recalculates_signed_pages_without_model_or_writes(smart_panel, imap, monkeypatch):
    http, _, wakeup, model = smart_panel
    monkeypatch.setattr(filing_api, "PAGE_SIZE", 1)
    original = (await http.post(PROPOSE, json=PATH)).json()
    assert original["destinations"] == ["Billing", "Nested/Invoices"]
    edited = rule(SUGGESTED["name"], "Nested/Invoices", "dispatch")
    request = {**PATH, "rules": [edited]}
    imap.reset_mock()
    response = await http.post(PREVIEW, json=request)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["token"] and result["token"] != original["token"]
    assert result["destinations"] == original["destinations"]
    assert result["rules"] == [{"rule": edited, "reason": ""}]
    assert result["total"] == 2 and result["next_offset"] == 1
    assert result["messages"][0]["rule_name"] == ORIGINAL["name"]
    body = confirmation(result)
    page = await http.post("smart-filing/page", json={**body, "offset": 1})
    assert page.status_code == 200 and page.json()["next_offset"] is None, page.text
    assert [(m["archive_id"], m["destination"]) for m in page.json()["messages"]] == [(1, "Nested/Invoices")]
    assert (await http.post(CONFIRM, json={**request, "token": original["token"]})).status_code == 409
    assert (await http.get("filing-filters")).json()["rules"] == [ORIGINAL]
    assert not wakeup.is_set() and not imap.mock_calls
    saved = await http.post(CONFIRM, json=body)
    assert saved.status_code == 200 and saved.json()["queued"] == 2, saved.text
    assert (await http.get("filing-filters")).json()["rules"] == [ORIGINAL, edited]
    assert wakeup.is_set()
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_edit_rejects_unsafe_targets_and_invalid_rules(smart_panel):
    http, _, wakeup, model = smart_panel
    for target in ("Missing", "Sent"):
        response = await http.post(PREVIEW, json={**PATH, "rules": [rule(destination=target)]})
        assert response.status_code == 409, response.text
    for rules in ([], [rule(destination="INBOX")], [rule(term="Re:")], [rule(term="vip-773")],
                  [rule(name=" Priority SUPPLIER ")], [rule(), rule("Other")],
                  [{**SUGGESTED, "enabled": False}]):
        response = await http.post(PREVIEW, json={**PATH, "rules": rules})
        assert response.status_code == 422, response.text
    model.assert_not_awaited()
    assert (await http.get("filing-filters")).json()["rules"] == [ORIGINAL] and not wakeup.is_set()


@pytest.mark.asyncio
async def test_pages_share_the_entire_reviewed_plan_without_saving(smart_panel, monkeypatch):
    http, sessions, wakeup, model = smart_panel
    monkeypatch.setattr(filing_api, "PAGE_SIZE", 1)
    proposed = await http.post(PROPOSE, json=PATH)
    assert proposed.status_code == 200, proposed.text
    first = proposed.json()
    assert first["total"] == 3 and first["next_offset"] == 1
    assert [row["archive_id"] for row in first["messages"]] == [2]
    body = confirmation(first)
    page_url = "smart-filing/page"
    second = await http.post(page_url, json={**body, "offset": first["next_offset"]})
    assert second.status_code == 200 and second.json()["total"] == 3, second.text
    assert [(row["archive_id"], row["destination"]) for row in second.json()["messages"]] == [(8, "Nested/Invoices")]
    last = await http.post(page_url, json={**body, "offset": second.json()["next_offset"]})
    assert last.status_code == 200 and last.json()["next_offset"] is None
    assert [row["archive_id"] for row in last.json()["messages"]] == [1]
    assert (await http.get("filing-filters")).json()["rules"] == [ORIGINAL] and not wakeup.is_set()
    # This change only affects a later page. The response and confirmation must agree on the whole plan.
    async with sessions() as db:
        row = await db.get(Email, 1)
        row.subject = "Changed subject without the marker"
        await db.commit()
        await publish(db)
    assert (await http.post(page_url, json={**body, "offset": 1})).status_code == 409
    assert (await http.post(CONFIRM, json=body)).status_code == 409
    assert not wakeup.is_set()
    refreshed = (await http.post(PROPOSE, json=PATH)).json()
    assert refreshed["total"] == 2 and len(refreshed["messages"]) == 1
    confirmed = await http.post(CONFIRM, json=confirmation(refreshed))
    assert confirmed.status_code == 200 and confirmed.json()["queued"] == 2, confirmed.text
    assert model.await_count == 2 and wakeup.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["incoming", "uid", "saved_rules", "token", "rule", "source"])
async def test_confirmation_rechecks_only_reviewed_plan(smart_panel, change):
    http, sessions, wakeup, _ = smart_panel
    preview = await http.post(PROPOSE, json=PATH)
    assert preview.status_code == 200, preview.text
    payload = confirmation(preview.json())
    if change in {"incoming", "uid"}:
        async with sessions() as db:
            if change == "incoming":
                await letter(db, 120, "FREIGHT-771 follow-up", "INBOX")
            else:
                # Same original in the same folder can acquire a different server locator.
                copy = await db.scalar(select(EmailMailbox).where(EmailMailbox.email_id == 1))
                copy.uid = 150
            await db.commit()
            await publish(db)
    elif change == "saved_rules":
        saved = await http.put("filing-filters", json={"revision": 1, "rules": []})
        assert saved.status_code == 200
    elif change == "rule":
        payload["rules"][0]["destination"] = "Nested/Invoices"
    elif change == "source":
        payload["path"] = "Billing"
    else:
        payload["token"] = "x" + payload["token"]
    wakeup.clear()
    before = (await http.get("filing-filters")).json()
    result = await http.post(CONFIRM, json=payload)
    assert result.status_code == 409, result.text
    assert (await http.get("filing-filters")).json() == before and not wakeup.is_set()


@pytest.mark.asyncio
async def test_empty_result_and_owner_only(smart_panel, monkeypatch):
    http, _, wakeup, model = smart_panel
    model.return_value = []
    empty = await http.post(PROPOSE, json=PATH)
    assert empty.status_code == 200 and empty.json()["reason"] and empty.json()["token"] is None, empty.text
    assert not empty.json()["rules"] and not wakeup.is_set()
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.post(PROPOSE, json=PATH)).status_code in {401, 403}
    assert (await http.post(PREVIEW, json={**PATH, "rules": [SUGGESTED]})).status_code in {401, 403}
    assert (await http.post(CONFIRM, json={**PATH, "rules": [SUGGESTED], "token": "test"})).status_code in {401, 403}
    model.assert_awaited_once()
