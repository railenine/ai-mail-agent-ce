from datetime import UTC, date, datetime, timedelta
import json
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.api import context_analysis, mail_today, panel_login
from src.config import settings
from src.db import Email, MailPlan, ReplyWait
from src.mail.message_marks import owner_key
from test_folder_threading import panel  # noqa: F401

TODAY = "context/today"
SUMMARY = TODAY + "/summary"
NOW = datetime(2026, 3, 29, 22, 30, tzinfo=UTC)
PARAMS = {"zone": "Europe/Moscow"}


def letter(uid, **fields):
    attrs = dict(id=uid, sender="Anna", message_id=f"<{uid}@test.example>",
                 subject="Delivery", received_at=NOW, body_text=f"Ship order {uid} on Monday.",
                 raw_archive_path=f"synthetic/{uid}.eml")
    return Email(**(attrs | fields))


@pytest.mark.asyncio
async def test_today_uses_calendar_zones_excludes_trash_and_never_touches_flags(panel, monkeypatch):
    client, sessions = panel
    monkeypatch.setattr(mail_today, "_now", lambda: NOW)
    ask = AsyncMock()
    monkeypatch.setattr(context_analysis, "ask_context", ask)
    async with sessions.begin() as db:
        db.add_all([letter(1, follow_up="todo"), letter(2, follow_up="in_progress"),
                    letter(3, follow_up="done"), letter(4, follow_up="todo", archive_trashed_at=NOW),
                    letter(5, follow_up="todo"), letter(6, received_at=NOW - timedelta(hours=5))])
        await db.flush()
        for uid in range(1, 6):
            # Deadlines live in their own time zone; UTC is still March 29.
            db.add(MailPlan(owner=owner_key() if uid != 5 else "other", key=str(uid), email_id=uid,
                            due_date=date(2026, 3, 29), timezone="UTC" if uid == 1 else PARAMS["zone"]))
        for uid in [1, 2, 4, 5, 6]:
            db.add(ReplyWait(owner=owner_key() if uid != 5 else "other", recipient="buyer@example.test",
                             message_id=f"<{uid}@test.example>", email_id=uid if uid != 6 else None,
                             remind_on=date(2026, 3, 30), timezone=PARAMS["zone"],
                             created_at=NOW, ended_at=NOW if uid == 2 else None))
    response = await client.get(TODAY, params=PARAMS)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert response.json() == dict(date="2026-03-30", zone="Europe/Moscow",
                                   counts=dict(tasks=1, late=1, mail=4, wait=2))
    for group, expected in (("tasks", [1]), ("late", [2]), ("wait", [1, None]), ("mail", [5, 3, 2, 1])):
        data = (await client.get(TODAY, params=dict(PARAMS, group=group))).json()
        assert [item["id"] for item in data["items"]] == expected
        assert not data["more"] and "Ship order" not in str(data)
    ask.assert_not_awaited()
    async with sessions() as db:
        msg = await db.get(Email, 1)
        assert not msg.is_read and msg.follow_up == "todo" and not msg.is_important


@pytest.mark.asyncio
async def test_today_dst_pages_stable_ties_and_limits_summary(panel, monkeypatch):
    client, sessions = panel
    monkeypatch.setattr(mail_today, "_now", lambda: NOW - timedelta(hours=3))
    params = {"zone": "Europe/Berlin", "group": "mail"}
    async with sessions.begin() as db:
        # 29 March 2026 in Berlin spans exactly [23:00Z, 22:00Z).
        start = datetime(2026, 3, 28, 23, tzinfo=UTC)
        db.add_all([letter(i, received_at=start) for i in range(1, 27)])
        db.add_all([letter(27, received_at=start - timedelta(seconds=1)),
                    letter(28, received_at=start + timedelta(hours=23))])
    data = (await client.get(TODAY, params=params)).json()
    assert data["counts"]["mail"] == 26 and data["more"]
    assert [r["id"] for r in data["items"]] == list(range(26, 1, -1))
    page2 = (await client.get(TODAY, params=dict(params, offset=25))).json()
    assert [r["id"] for r in page2["items"]] == [1] and not page2["more"]
    ask = AsyncMock(return_value=(json.dumps({"facts": [], "assumptions": []}), False))
    monkeypatch.setattr(context_analysis, "_ask", ask)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    digest = (await client.post(SUMMARY, params={"zone": params["zone"]})).json()
    assert digest["analysed"] == mail_today.SAMPLE and digest["partial"]
    payload = ask.await_args.args[1]
    assert [m["id"] for m in payload["messages"]] == list(range(26, 26 - mail_today.SAMPLE, -1))
    assert payload["date"] == "2026-03-29" and payload["zone"] == params["zone"]


@pytest.mark.asyncio
async def test_today_digest_is_explicit_with_verified_sources_and_distinct_assumptions(panel, monkeypatch):
    client, sessions = panel
    monkeypatch.setattr(mail_today, "_now", lambda: NOW)
    fact = {"text": "Отгрузка в понедельник", "sources": [{"id": 1, "quote": "Ship order 1 on Monday."}]}
    assumption = {"text": "Может потребоваться пропуск", "sources": [{"id": 1, "quote": "Ship order 1"}]}
    unverified = {"text": "Wrong date", "sources": [{"id": 1, "quote": "Tuesday"}]}
    missing = {"text": "Hidden", "sources": [{"id": 2, "quote": "Ship order 2"}]}
    ask = AsyncMock(return_value=json.dumps({"facts": [fact, unverified], "assumptions": [assumption, missing]}))
    monkeypatch.setattr(context_analysis, "ask_context", ask)
    assert (await client.post(SUMMARY, params=PARAMS)).json()["analysed"] == 0
    ask.assert_not_awaited()
    async with sessions.begin() as db:
        db.add_all([letter(1, follow_up="todo"), letter(2, archive_trashed_at=NOW)])
        await db.flush()
        db.add(MailPlan(owner=owner_key(), key="1", email_id=1, due_date=NOW.date(), timezone="UTC"))
    digest = (await client.post(SUMMARY, params=PARAMS)).json()
    assert digest["analysed"] == 1 and digest["partial"] and digest["unverified"] == 2
    assert [m["text"] for m in digest["facts"]] == [fact["text"]]
    assert [m["text"] for m in digest["assumptions"]] == [assumption["text"]]
    assert digest["facts"][0]["sources"][0]["sender"] == "Anna"
    message, = ask.await_args.args[2]["messages"]
    assert message["groups"] == ["tasks", "mail"]
    ask.return_value = json.dumps({"facts": [missing], "assumptions": []})
    assert (await client.post(SUMMARY, params=PARAMS)).status_code == 502
    async with sessions() as db:
        msg = await db.get(Email, 1)
        assert not msg.is_read and not msg.is_important


@pytest.mark.asyncio
async def test_today_owner_scope_and_input_validation(panel, monkeypatch):
    client, _ = panel
    for bad in [{"zone": "BAD"}, dict(PARAMS, group="all"), dict(PARAMS, offset=-1)]:
        assert (await client.get(TODAY, params=bad)).status_code == 422
    assert (await client.post(SUMMARY, params=PARAMS, headers={"Sec-Fetch-Site":"cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await client.get(TODAY, params=PARAMS)).status_code in (401, 403)
    assert (await client.post(SUMMARY, params=PARAMS)).status_code in (401, 403)
