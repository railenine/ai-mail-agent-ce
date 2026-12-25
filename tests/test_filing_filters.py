from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.api import panel_login, workspace
from src.config import settings
from src.db import Email, EmailMailbox
from src.db.archive_models import ImapFilingConfig, ImapFilingCursor, ImapFilingReceipt, PhysicalArchiveFolder
from src.mail.archive_workspace import workspace_archive
from src.mail import filing_filters
from src.mail.filing_filters import first_filing_match
from src.mail.folders import parse_folders
from src.mail.message_marks import account_key
from test_folder_threading import panel  # noqa: F401


def rule(name="Invoices", destination="Billing", term="invoice"):
    return {"name":name, "enabled":True, "destination":destination, "match":"all",
            "filters":[{"field":"subject","operator":"contains","value":term}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("sender, matches", [
    ("Supplier(Office）  <Sales@example.test>", True),
    ("Supplier（Office) <sales@example.test>", True),
    ("Supplier (Office) <sales@example.test>", True),
    ("Supplier（Office） <sales@example.test>", True),
    ("Supplier(Office） <sales@example.test.invalid>", False),
    ("Supplier(sales@example.test） <other@example.test>", False),
    ("Supplier(Office） <other@example.test>", False),
    ("Supplier(Office） <sales@example.test> <other@example.test>", False),
    ("Supplier(Office） <sales@example.test>\r\nTo: other@example.test", False),
])
async def test_exact_filing_sender_mixed_parentheses(sender, matches):
    exact = rule()
    exact["filters"] = [{"field":"sender", "operator":"equals", "value":"sales@example.test"}]
    row = SimpleNamespace(sender=sender, subject="invoice", recipients=[])
    fallback = rule(destination="Other")
    assert await filing_filters.match_filing_row(row, [exact, fallback]) == (
        exact if matches else fallback, False)


ROWS = [b'() "/" INBOX', b'() "/" Billing', b'() "/" Nested/Invoices', b'(\\Sent) "/" Sent',
        b'(\\Trash) "/" Deleted', b'(\\NoSelect) "/" Container', b'() "/" Collides',
        b'() "/" Ambiguous', b'() "/" Ambiguous']


@pytest.fixture
def imap(monkeypatch):
    client = AsyncMock()
    client.move_folder_listing.return_value = ROWS
    client.examine_move_folder.return_value = (52,3)

    @asynccontextmanager
    async def session():
        yield client
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(workspace, "imap_session", session)
    return client


@pytest.mark.asyncio
async def test_opt_in_and_verified_settings_do_not_touch_letters(panel, imap, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        db.add(PhysicalArchiveFolder(path="Collides",delimiter="/"))
        await db.commit()
    initial = (await http.get("filing-filters")).json()
    assert initial["rules"] == [] and initial["revision"] == 0
    targets = (await http.get("filing-filters/destinations")).json()["destinations"]
    assert set(targets) == {"Billing","Nested/Invoices","INBOX"}
    for path in ["Collides","Missing","Sent","Deleted","Container","Ambiguous"]:
        invalid = await http.put("filing-filters",json={"revision":0,"rules":[rule(destination=path)]})
        assert invalid.status_code == 409 and invalid.json()["detail"]["code"] == "destination_unavailable"
    payload = {"revision":0,"rules":[rule(),rule("Purchase","Nested/Invoices","PO-")]}
    first = await http.put("filing-filters",json=payload)
    assert first.is_success, first.text
    assert first.json()["revision"] == 1
    assert first.json()["source"] == "all"
    assert first.json()["rules"] == payload["rules"]
    assert (await http.put("filing-filters",json=payload)).status_code == 409
    key = account_key()
    async with sessions() as db:
        cfg = await db.get(ImapFilingConfig,key)
        assert cfg.destination_epochs == {"Billing":52,"Nested/Invoices":52}
        db.add(Email(id=8, message_id="stored",sender="owner@example.test",recipients=[]))
        await db.flush()
        db.add(ImapFilingCursor(account=key,source_folder="INBOX",revision=1,uid_validity=7,last_uid=3))
        db.add(ImapFilingReceipt(account=key,email_id=8,revision=1))
        await db.commit()
    # Saving an unchanged editor does not reprocess earlier arrivals or a manually returned receipt.
    noop = await http.put("filing-filters",json={**payload,"revision":1})
    assert noop.json()["revision"] == 1
    async with sessions() as db:
        assert (await db.get(ImapFilingCursor,(key,"INBOX"))).last_uid == 3
    monkeypatch.setattr(settings, "imap_enabled", False)
    off = await http.put("filing-filters",json={"revision":1,"rules":[]})
    assert off.status_code == 200 and off.json()["revision"] == 2, off.text
    assert (await http.get("filing-filters")).json()["rules"] == []
    async with sessions() as db:
        assert not list(await db.scalars(select(ImapFilingCursor)))
        assert (await db.get(ImapFilingReceipt,(key,8))).revision == 1
    imap.move_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_long_rule_list_round_trip_and_last_match(panel, imap):
    http, sessions = panel
    rules = [rule(f"Supplier {i}", term=f"[supplier-{i}]") for i in range(250)]
    saved = await http.put("filing-filters", json={"revision":0, "rules":rules})
    assert saved.is_success, saved.text
    stored = (await http.get("filing-filters")).json()["rules"]
    assert stored == rules
    async with sessions() as db:
        db.add(Email(id=1, message_id="last-match", sender="owner@example.test", recipients=[],
                     subject="Quote [supplier-249]", raw_archive_path="stored.eml"))
        await db.flush()
        assert await first_filing_match(db, 1, stored) == (rules[-1], False)


@pytest.mark.asyncio
async def test_scope_and_rule_semantics_in_preview(panel, imap, monkeypatch):
    http, sessions = panel
    boxes = parse_folders(ROWS)
    snapshot = SimpleNamespace(folders=boxes, coverage={f.path:SimpleNamespace(validity=7) for f in boxes})
    monkeypatch.setattr(workspace_archive,"verified_catalog",lambda db:snapshot)
    async with sessions() as db:
        for i, folder in enumerate(["Billing","INBOX","Nested/Invoices","Sent",None]):
            db.add(Email(id=i+1,message_id=f"m{i}",sender="supplier@example.test",subject="Invoice",
                         recipients=[],body_html="<p>AB<strong>C</strong>D</p><script>hidden</script>",
                         raw_archive_path="stored.eml"))
            await db.flush()
            if folder:
                db.add(EmailMailbox(email_id=i+1,folder=folder,uid_validity=7,uid=i+1,last_seen_at=datetime.now(UTC)))
        await db.commit()
    condition = {"field":"text","operator":"equals","value":"abcd"}
    first = {**rule(), "filters":[condition], "destination":"Billing"}
    second = rule("Catch all","Nested/Invoices")
    response = await http.post("filing-filters/preview",json={"rules":[first,second]})
    assert response.status_code == 200,response.text
    result = response.json()
    assert result["examined"] == 3 and result["already_in_destination"] == 1 and not result["truncated"]
    assert [g["messages"] for g in result["groups"]] == [2,0]
    assert (await http.get("filing-filters")).json()["revision"] == 0
    async with sessions() as db:
        assert await first_filing_match(db,2,[first,second]) == (first,False)
        assert await first_filing_match(db,2,[{**first,"enabled":False},second]) == (second,False)
    imap.move_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_requires_owner_and_current_revision(panel, imap, monkeypatch):
    http, _ = panel
    payload = {"rules":[rule()]}
    assert (await http.put("filing-filters",json=payload)).status_code == 422
    assert (await http.put("filing-filters",json={"revision":0,"rules":[rule(),rule()]})).status_code == 422
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    for route, method in [("filing-filters","GET"),("filing-filters","PUT"),
                          ("filing-filters/destinations","GET"),("filing-filters/preview","POST")]:
        r = await http.request(method,route,json={**payload,"revision":0} if method!="GET" else None)
        assert r.status_code in {401,403},r.text


@pytest.mark.asyncio
async def test_unavailable_body_cannot_preempt_or_fall_through_to_incorrect_move(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(filing_filters, "HTML_CHARS", 32)
    body = {"field":"text","operator":"contains","value":"invoice"}
    sender = {"field":"sender","operator":"equals","value":"supplier@example.test"}
    later = rule("Lower priority")
    async with sessions() as db:
        db.add(Email(id=8,message_id="too-large",raw_archive_path="stored.eml",sender="supplier@example.test",
                     subject="invoice",body_html="<p>"+"a"*32+"</p>"))
        await db.commit()
        unknown = {**rule("HTML"),"filters":[body,sender]}
        assert await first_filing_match(db,8,[unknown,later]) == (None,True)
        either = {**unknown,"match":"any"}
        assert await first_filing_match(db,8,[either,later]) == (either,False)
        no_match = {**unknown,"filters":[body,{**sender,"value":"someone@example.org"}]}
        assert await first_filing_match(db,8,[no_match,later]) == (later,False)


@pytest.mark.asyncio
async def test_preview_rejects_multiple_live_sources_and_changed_destination_epoch(panel, imap, monkeypatch):
    http, sessions = panel
    config = {"rules":[rule()], "revision":0}
    assert (await http.put("filing-filters",json=config)).status_code == 200
    # The catalog now observes a replacement mailbox called Billing (new epoch 64, approved epoch was 52).
    boxes = parse_folders(ROWS)
    epochs = {f.path:SimpleNamespace(validity=64 if f.path == "Billing" else 7) for f in boxes}
    snapshot = SimpleNamespace(folders=boxes, coverage=epochs)
    monkeypatch.setattr(workspace_archive, "verified_catalog", lambda db:snapshot)
    async with sessions() as db:
        for i, locations in enumerate([
            ["INBOX"], ["INBOX","Nested/Invoices"], ["INBOX","INBOX"], ["INBOX","Billing"], ["Billing"],
        ], start=1):
            db.add(Email(id=i,message_id=f"locations-{i}",sender="supplier@example.test",
                         subject="Invoice",raw_archive_path=f"{i}.eml"))
            await db.flush()
            for n, folder in enumerate(locations):
                db.add(EmailMailbox(email_id=i, folder=folder, uid=i*10+n, uid_validity=epochs[folder].validity,
                                    last_seen_at=datetime.now(UTC)))
        await db.commit()
    current = (await http.post("filing-filters/preview",json=config)).json()
    assert current["examined"] == 5 and current["groups"][0]["messages"] == 0
    assert current["already_in_destination"] == 1 and current["unavailable"] == 4
    # A new rule version binds to the newly observed epoch on save. Only the single source becomes eligible.
    edited = (await http.post("filing-filters/preview",json={"rules":[rule("Revised invoices")]})).json()
    assert edited["groups"][0]["messages"] == 1
    assert edited["already_in_destination"] == 1 and edited["unavailable"] == 3

    # A previous MOVE may have reached the server. Editing a rule cannot prove an outcome.
    async with sessions() as db:
        db.add(ImapFilingReceipt(account=account_key(), email_id=1, revision=1, state="uncertain"))
        await db.commit()
    uncertain = (await http.post("filing-filters/preview",json={"rules":[rule("Revised invoices")]})).json()
    assert uncertain["groups"][0]["messages"] == 0 and uncertain["unavailable"] == 4


@pytest.mark.asyncio
async def test_resume_rebinds_destination_and_restarts_at_oldest(panel, imap):
    http, sessions = panel
    payload = {"rules":[rule()], "revision":0}
    assert (await http.put("filing-filters",json=payload)).status_code == 200
    key = account_key()
    async with sessions() as db:
        current = await db.get(ImapFilingConfig,key)
        current.last_error, current.last_error_folder, current.last_error_uid = "destination_epoch_changed","INBOX",123
        db.add(Email(id=8, message_id="already-filed", sender="owner@example.test", recipients=[]))
        await db.flush()
        db.add(ImapFilingReceipt(account=key,email_id=8,revision=1))
        db.add(ImapFilingCursor(account=key,source_folder="INBOX",revision=1,uid_validity=99,last_uid=123))
        await db.commit()
    imap.examine_move_folder.return_value = (64,0)
    unchanged = await http.put("filing-filters",json={**payload,"revision":1})
    assert unchanged.status_code == 200 and unchanged.json()["revision"] == 1
    assert unchanged.json()["last_error"] == "destination_epoch_changed"
    async with sessions() as db:
        assert (await db.get(ImapFilingCursor,(key,"INBOX"))).last_uid == 123
        assert (await db.get(ImapFilingConfig,key)).destination_epochs == {"Billing":52}
    invalid = await http.put("filing-filters",json={"rules":[rule(destination="INBOX")],"revision":1,"retry_skipped":True})
    assert invalid.status_code == 409
    saved = await http.put("filing-filters",json={**payload,"revision":1,"retry_skipped":True})
    assert saved.status_code == 200 and saved.json()["last_error"] is None
    assert saved.json()["revision"] == 1
    async with sessions() as db:
        assert (await db.get(ImapFilingConfig,key)).destination_epochs == {"Billing":64}
        assert not list(await db.scalars(select(ImapFilingCursor)))
        assert (await db.get(ImapFilingReceipt,(key,8))).revision == 1
