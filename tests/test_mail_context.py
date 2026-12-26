"""Owner-only, independent visit and glossary state on synthetic archives."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from src.api import archive_assist, mail_context, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email
from src.mail import context_store
from test_folder_threading import panel, RULES, seed  # noqa: F401

OVERVIEW = "context/overview"
GLOSSARY = "context/glossary"


async def add_message(db, i, *, subject="Offer", date=3, folder="INBOX", **kw):
    db.add(Email(id=i, message_id=f"<{i}@example.test>", sender=f"private{i}@example.test", is_read=False,
                 recipients=[], subject=subject, raw_archive_path=f"synthetic/{i}.eml",
                 received_at=datetime(2026, 1, date, tzinfo=timezone.utc), **kw))
    await db.flush()
    db.add(ArchivedFolderMembership(email_id=i, folder=folder, is_read=False))


@pytest.mark.asyncio
async def test_visit_survives_new_anchor_and_late_mail_without_storing_text(panel, monkeypatch, tmp_path):
    http, sessions = panel
    async with sessions.begin() as db:
        await add_message(db, 1, body_text="PRIVATE LETTER " * 120)
        await add_message(db, 2, date=4, folder="Sent", imap_identifiers=["<1@example.test>"],
                          body_text=" \t\r\n", body_html="<p>PRIVATE REPLY</p><script>hidden</script>")
        await add_message(db, 3, subject="Other", body_text="Unrelated")
        await add_message(db, 4, body_text="Trashed", archive_trashed_at=datetime.now(timezone.utc))
    scope = dict(email_id=1, thread_anchor=2)
    invalid = await http.post(OVERVIEW, json=scope | {"email_id": 3})
    assert invalid.status_code == 409
    first = await http.post(OVERVIEW, json=scope)
    assert first.status_code == 200 and "no-store" in first.headers["Cache-Control"]
    initial = first.json()
    assert initial["total"] == 2 and initial["previous"] is None
    assert [m["id"] for m in initial["fresh"]] == [1, 2]
    assert len(initial["fresh"][0]["quote"]) == 320
    assert initial["fresh"][1]["quote"] == "PRIVATE REPLY"
    assert datetime.fromisoformat(initial["fresh"][0]["date"]).tzinfo
    async with sessions.begin() as db:
        assert not (await db.get(Email, 1)).is_read
        assert not (await db.get(ArchivedFolderMembership, (2, "Sent"))).is_read
        await add_message(db, 5, date=1, body_text="Late", imap_identifiers=["<1@example.test>"])
    second = (await http.post(OVERVIEW, json=dict(email_id=5, thread_anchor=5))).json()
    assert second["total"] == 3 and second["previous"] == initial["visited"]
    assert [m["id"] for m in second["fresh"]] == [5]
    assert not (await http.post(OVERVIEW, json=scope)).json()["fresh"]
    assert (await http.post(OVERVIEW, json=dict(email_id=3, thread_anchor=3))).json()["previous"] is None
    raw = next(tmp_path.glob(".hermes-context/*.sqlite3")).read_bytes()
    assert b"PRIVATE" not in raw and b"private1" not in raw and b"Offer" not in raw
    monkeypatch.setattr(settings, "imap_user", "other@example.test")
    assert (await http.post(OVERVIEW, json=scope)).json()["previous"] is None


@pytest.mark.asyncio
async def test_folder_rules_use_entire_group_and_do_not_mix_scopes(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db)
    saved = await http.put("folder-threading", params={"path":"Закупки"},
                           json={"mode":"rules", "rules":RULES, "revision":0})
    assert saved.status_code == 200
    scope = dict(folder_path="Закупки", thread_anchor=15, email_id=2)
    visit = (await http.post(OVERVIEW, json=scope)).json()
    assert len(visit["fresh"]) == visit["total"] == 15
    again = (await http.post(OVERVIEW, json=scope | {"thread_anchor":7})).json()
    assert not again["fresh"] and again["previous"] == visit["visited"]
    other = await http.post(OVERVIEW, json=dict(thread_anchor=2, email_id=2))
    assert other.json()["previous"] is None
    mixed = await http.post(OVERVIEW, json=scope | {"agent_folder_id":7})
    assert mixed.status_code == 422


@pytest.mark.asyncio
async def test_partial_visit_preserves_known_ids_and_does_not_consume_missing_messages(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        for i in [1, 2, 3]:
            await add_message(db, i, body_text=str(i))
    members = AsyncMock(return_value=([1, 2], False))
    monkeypatch.setattr(archive_assist, "member_ids", members)
    scope = dict(agent_folder_id=8, email_id=1, thread_anchor=1)
    first = (await http.post(OVERVIEW, json=scope)).json()
    assert first["previous"] is None
    members.return_value = ([1, 3, 4], False)
    assert (await http.post(OVERVIEW, json=scope)).status_code == 409
    members.return_value = ([1], True)
    partial = (await http.post(OVERVIEW, json=scope)).json()
    assert partial["partial"] and partial["previous"] == first["visited"]
    members.return_value = ([1, 2, 3], False)
    last = (await http.post(OVERVIEW, json=scope)).json()
    assert [m["id"] for m in last["fresh"]] == [3]
    assert last["previous"] == partial["visited"] and not last["partial"]
    assert (await http.post(OVERVIEW, json=scope | {"agent_folder_id":9})).json()["previous"] is None


@pytest.mark.asyncio
async def test_concurrent_visits_advance_once_without_changing_glossary(panel):
    http, _ = panel
    ids = list(range(1, 306))
    initial = (await http.get(GLOSSARY)).json()
    visits = await asyncio.gather(*(asyncio.to_thread(context_store.record_visit, "a", ids) for _ in range(3)))
    assert sum(prev is None for prev, _, _ in visits) == 1
    assert sorted(len(fresh) for _, _, fresh in visits) == [0, 0, len(ids)]
    assert (await http.get(GLOSSARY)).json() == initial


@pytest.mark.asyncio
async def test_glossary_edit_version_conflict_owner_and_rejection(panel, monkeypatch):
    http, _ = panel
    response = await http.get(GLOSSARY)
    assert "no-store" in response.headers["Cache-Control"]
    initial = response.json()
    assert initial["items"] == []
    item = dict(term="SKU", meaning="Артикул\nтовара")
    payload = dict(initial, items=[item])
    result = await http.put(GLOSSARY, json=payload)
    assert result.status_code == 200 and result.json()["items"] == [item]
    assert await mail_context.glossary_items() == [item]
    assert (await http.get(GLOSSARY)).json() == result.json()
    assert (await http.put(GLOSSARY, json=initial)).status_code == 409
    for extra in [dict(term=" "), dict(term="X"*161), dict(meaning=" "), dict(meaning="X"*1601),
                  dict(term="sＫu"), dict(term="PRIVATE\nline"), dict(meaning="PRIVATE\x00")]:
        invalid = dict(result.json(), items=[item, item | extra])
        error = await http.put(GLOSSARY, json=invalid)
        assert error.status_code == 422 and "PRIVATE" not in error.text
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "other@example.test")
        assert await mail_context.glossary_items() == []
        assert (await http.put(GLOSSARY, json=payload)).status_code == 409
    cleared = await http.put(GLOSSARY, json=dict(result.json(), items=[]))
    assert cleared.json()["items"] == [] and cleared.json()["revision"] != initial["revision"]
    assert (await http.put(GLOSSARY, json=payload)).status_code == 409


@pytest.mark.asyncio
async def test_context_requires_owner_and_same_origin(panel, monkeypatch):
    http, _ = panel
    body = {"email_id": 1, "thread_anchor": 1}
    cross = {"Sec-Fetch-Site":"cross-site"}
    assert (await http.post(OVERVIEW, json=body, headers=cross)).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.get(GLOSSARY)).status_code in (401, 403)
    assert (await http.post(OVERVIEW, json=body)).status_code in (401, 403)
