"""Owner-only calendar metadata, exact identities and no IMAP side effects."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.db import ArchivedFolderMembership, Email, EmailMailbox, MailPlan, ReplyWait
from src.mail.message_marks import owner_key
from test_flag_tasks import live
from test_folder_threading import panel  # noqa: F401


async def seed(sessions):
    async with sessions() as db:
        for i in [1, 2]:
            db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="test@example.test",
                         imap_identifiers=["<1@example.test>"] if i == 2 else [], follow_up="todo",
                         received_at=datetime(2026, 1, i, tzinfo=UTC), subject=f"Order {i}",
                         body_text="Private body", raw_archive_path=f"{i}.eml"))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="INBOX", is_read=False))
        db.add(EmailMailbox(email_id=1, folder="INBOX", uid_validity=9, uid=1, last_seen_at=datetime.now(UTC)))
        await db.commit()


@pytest.mark.asyncio
async def test_planner(panel):
    http, sessions = panel
    await seed(sessions)
    target = dict(archive_id=1)
    reminder = dict(action="date", target=target, due_date="2099-12-03",
                    remind_at="2099-12-03T02:25:00+03:00", timezone="Europe/Moscow")
    saved = await http.patch("followup", json=reminder)
    assert saved.status_code == 200 and saved.json()["remind_at"].startswith("2099-12-02T23:25")
    for patch in ({"timezone": "bad/zone"}, {"remind_at": "2021-12-29T14:00Z"},
                  {"remind_at": "2099-12-03T10:00"}, {"due_date": None}, {"target": {}}):
        assert (await http.patch("followup", json=reminder | patch)).status_code == 422
    assert (await http.patch("followup", json=reminder | {"target": {"archive_id": 99}})).status_code == 409
    live_target = dict(folder="INBOX", uid_validity=9, uid=1)
    assert (await http.patch("followup", json=dict(action="mute", target=live_target, muted=True))).status_code == 200
    snooze = dict(action="snooze", target=target, until="2099-11-07T04:30:00Z")
    assert (await http.patch("followup", json=snooze)).status_code == 200
    assert (await http.patch("followup", json=snooze | {"until": "2020-01-01T04:30Z"})).status_code == 422
    r = await http.get("followup")
    assert "no-store" in r.headers["cache-control"]
    p, = r.json()["items"]
    assert p["archive_id"] == 1 and p["live_keys"] == [live_target] and p["muted"]
    assert p["due_date"] == reminder["due_date"] and datetime.fromisoformat(p["until"]) == datetime.fromisoformat(snooze["until"])
    result = await http.post("followup/choices", json={"targets": [target, live_target, {"archive_id": 2}]})
    assert "Private body" not in result.text
    assert [r["subject"] for r in result.json()["items"]] == ["Order 1", "Order 1", "Order 2"]
    for clear in (snooze | {"until": None}, reminder | {"remind_at": None, "due_date": None}):
        assert (await http.patch("followup", json=clear)).status_code == 200
    p, = (await http.get("followup")).json()["items"]
    assert p["muted"] and p["until"] is None and p["due_date"] is None
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == "todo"
        assert not (await db.get(ArchivedFolderMembership, (1, "INBOX"))).is_read
        assert (await db.scalar(select(EmailMailbox))).uid == 1


@pytest.mark.asyncio
async def test_pending_promotes_only_same_uid_epoch(panel):
    http, sessions = panel
    await seed(sessions)
    async with sessions() as db:
        db.add(live(7))
        await db.commit()
    ref = dict(folder="INBOX", uid_validity=9, uid=7)
    body = dict(action="date", target=ref, due_date="2026-01-01", remind_at=None, timezone="UTC")
    assert (await http.patch("followup", json=body)).status_code == 200
    async with sessions() as db:
        db.add(EmailMailbox(email_id=2, folder="INBOX", uid_validity=10, uid=7, last_seen_at=datetime.now(UTC)))
        await db.commit()
    p, = (await http.get("followup")).json()["items"]
    assert p["archive_id"] is None and p["live_keys"] == [ref]
    async with sessions() as db:
        db.add(EmailMailbox(email_id=2, folder="INBOX", uid_validity=9, uid=7, last_seen_at=datetime.now(UTC)))
        await db.commit()
    p, = (await http.get("followup")).json()["items"]
    assert p["archive_id"] == 2 and p["due_date"] == body["due_date"]


@pytest.mark.asyncio
async def test_pending_reminder_owner_and_closed_conflict(panel):
    http, sessions = panel
    now = datetime.now(UTC)
    async with sessions() as db:
        db.add(MailPlan(owner="other", key="private", muted=True))
        for who in ("other", owner_key()):
            db.add(ReplyWait(message_id=f"<{who}@example.test>", recipient="a@example.test",
                             owner=who, created_at=now, timezone="UTC", remind_on=now.date()))
        await db.commit()
    summary = (await http.get("followup")).json()
    w, = summary["pending"]
    assert not summary["items"] and w["message_id"] == f"<{owner_key()}@example.test>"
    update = dict(action="wait", message_id=w["message_id"], timezone="UTC",
                  remind_on=str(now.date() + timedelta(days=1)))
    assert (await http.patch("followup", json=update | {"message_id": "<other@example.test>"})).status_code == 409
    assert (await http.patch("followup", json=update)).json()["wait"]["remind_on"] == update["remind_on"]
    assert (await http.patch("followup", json=update | {"end": True})).json()["wait"]["ended_at"]
    assert (await http.patch("followup", json=update)).status_code == 409
    assert (await http.get("followup")).json()["pending"] == []


@pytest.mark.asyncio
async def test_quiet_thread_and_snoozed_group_representative(panel):
    http, sessions = panel
    await seed(sessions)
    params = dict(path="INBOX", archive_first="true")
    row, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert row["archive_id"] == 2
    quiet = dict(action="quiet", target={"archive_id": 1}, muted=True, origin_folder="INBOX")
    assert (await http.patch("followup", json=quiet)).status_code == 200
    snooze = dict(action="snooze", target={"archive_id": 2}, until="2099-12-01T10:00:00Z")
    assert (await http.patch("followup", json=snooze)).status_code == 200
    plans = {p["archive_id"]:p for p in (await http.get("followup")).json()["items"]}
    assert plans[1]["quiet_thread"] and not plans[1]["muted"] and plans[2]["quiet"]
    assert set(plans[1]["quiet_ids"]) == {1, 2}
    row, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert row["archive_id"] == 1 and row["group_anchor_id"] == 2
    assert set(row["archive_ids"]) == {1,2} and row["message_count"] == 2
    await http.patch("followup", json=quiet | {"muted": False})
    p, = (await http.get("followup")).json()["items"]
    assert p["archive_id"] == 2 and not p.get("quiet")
    await http.patch("followup", json=snooze | {"until": None})
    row, = (await http.get("folders/threads", params=params)).json()["threads"]
    assert row["archive_id"] == 2
