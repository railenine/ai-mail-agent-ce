"""Reconcile separated Inbox and filing observations without guessing from subjects."""
from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db.archive_models import ImapFilingConfig, PhysicalArchiveFolder
from src.mail.message_marks import account_key
from test_archive_first_workspace import panel  # noqa: F401


def rule(destination="Filed", *, enabled=True):
    return {"name": destination, "enabled": enabled, "destination": destination, "match": "all",
            "filters": [{"field": "subject", "operator": "contains", "value": "dispatch"}]}


async def configure(engine, rules, filed_epoch=15):
    sessions = async_sessionmaker(engine)
    async with sessions.begin() as db:
        db.add(ImapFilingConfig(account=account_key(), revision=1, rules=rules,
                                destination_epochs={"Filed": filed_epoch, "Empty": 15}))


async def rows_in(http, path):
    response = await http.get("folders/threads", params={"path": path, "archive_first": "true"})
    assert response.status_code == 200, response.text
    return response.json()["threads"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target_first", [True, False], ids=["copy-before-expunge", "expunge-before-copy"])
async def test_two_complete_scans_reconcile_only_rule_matched_inbox(panel, target_first):
    mail, sync, _, http, _, engine = panel
    await configure(engine, [rule()])
    wire = mail.add("INBOX", 2, "dispatch", 1)
    header, _ = mail.messages["INBOX"][2]
    await sync()
    initial, = await rows_in(http, "INBOX")
    original = initial["archive_id"]
    if target_first:
        mail.messages["Filed"][9] = replace(header, uid=9, unread=False), wire
    else:
        del mail.messages["INBOX"][2]
    await sync()
    intermediate, = await rows_in(http, "INBOX")
    assert intermediate["archive_id"] == original
    assert intermediate["uids"] == ([2] if target_first else [])
    if target_first:
        del mail.messages["INBOX"][2]
    else:
        mail.messages["Filed"][9] = replace(header, uid=9, unread=False), wire
    await sync()
    for _ in range(2):
        assert await rows_in(http, "INBOX") == []
        filed, = await rows_in(http, "Filed")
        assert (filed["archive_id"], filed["uids"], filed["unread"]) == (original, [9], False)
        assert (await http.get(f"archive/{original}/original")).content == wire
        await sync()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["earlier-rule", "disabled", "destination-epoch", "multiple-uids",
                                    "multiple-folders", "different-original", "inbox-epoch", "other-source",
                                    "folder-conflict"])
async def test_uncertain_or_unapproved_filing_keeps_the_old_membership(panel, change):
    mail, sync, _, http, _, engine = panel
    rules = [rule(enabled=change != "disabled")]
    if change == "earlier-rule":
        rules.insert(0, rule("Empty"))
    await configure(engine, rules, filed_epoch=14 if change == "destination-epoch" else 15)
    source = "Empty" if change == "other-source" else "INBOX"
    wire = mail.add(source, 2, "dispatch", 1)
    header, _ = mail.messages[source][2]
    await sync()
    initial, = await rows_in(http, source)
    if change == "different-original":
        # Same subject and same Message-ID, but a different MIME body.
        mail.add("Filed", 9, "unrelated", 1, own_name="dispatch", topic=header.subject)
    else:
        mail.messages["Filed"][9] = replace(header, uid=9), wire
    if change == "multiple-uids":
        mail.messages["Filed"][10] = replace(header, uid=10), wire
    if change == "multiple-folders":
        mail.messages["Empty"][3] = replace(header, uid=3), wire
    if change == "folder-conflict":
        async with async_sessionmaker(engine).begin() as db:
            db.add(PhysicalArchiveFolder(path="Empty", delimiter="/"))
        mail.messages["Empty"][3] = replace(header, uid=3), wire
    await sync()
    del mail.messages[source][2]
    if change == "inbox-epoch":
        mail.epochs[source] += 1
    await sync()
    detached, = await rows_in(http, source)
    assert detached["archive_id"] == initial["archive_id"] and detached["uids"] == []
    assert (await http.get(f"archive/{detached['archive_id']}/original")).content == wire
