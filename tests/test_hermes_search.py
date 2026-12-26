"""An explicit model proposal, followed by a separate local archive search."""
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from src.api import context_analysis, mail_search, search_conditions
from src.api.mail_settings import SavedQuery
from src.config import settings
from src.db import Email
from src.main import app
from test_workspace_search import database, panel  # noqa: F401


INTERPRET = "/api/workspace/search/interpret"
SEARCH = "/api/workspace/search"
QUESTION = dict(phrase="Найди КП от Анны с файлами за неделю в папке Тест", timezone="Europe/Moscow")
CONDITIONS = dict(sender="анна", period="week", clip=True, timezone="Europe/Moscow")


@pytest.mark.asyncio
async def test_interpret_requires_owner():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost") as client:
        response = await client.post(INTERPRET, json=QUESTION)
        assert response.status_code in {401, 403}


@pytest.mark.asyncio
async def test_model_only_sees_phrase_no_auto_search(panel, monkeypatch):
    draft = dict(sender="Анна", text="КП", period="week", clip=True, warning="Папка не учитывается.")
    model = AsyncMock(return_value=("```json\n" + json.dumps(draft) + "\n```", False))
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(context_analysis, "_ask", model)
    monkeypatch.setattr(mail_search, "archive_page", AsyncMock(side_effect=AssertionError))
    response = await panel.post(INTERPRET, json=QUESTION)
    assert response.status_code == 200 and response.json() == draft
    assert "no-store" in response.headers["cache-control"]
    assert model.await_args.args[1] == {"phrase": QUESTION["phrase"]}
    for bad in (dict(phrase=" "), dict(phrase="x" * 1001), dict(timezone="../invalid"), dict(scope="archive")):
        response = await panel.post(INTERPRET, json=QUESTION | bad)
        assert response.status_code == 422 and QUESTION["phrase"] not in response.text
    model.assert_awaited_once()
    for bad in (dict(period="yesterday"), dict(sender="hidden\nfield"), dict(scope="imap"), dict(clip="true")):
        model.return_value = (json.dumps(draft | bad), False)
        response = await panel.post(INTERPRET, json=QUESTION)
        assert response.status_code == 502 and "hidden" not in response.text


@pytest.mark.parametrize("data", [
    {"scope": "imap"}, {"scope": "folder", "source": "archive", "path": "INBOX"},
    {"conditions": {"timezone": "UTC", "sender": "  "}}, {"conditions": None},
    {"conditions": CONDITIONS | {"period": "month"}}, {"conditions": CONDITIONS | {"timezone": "invalid"}},
    {"conditions": CONDITIONS | {"clip": 1}}, {"conditions": CONDITIONS | {"sender": "\n"}},
])
def test_conditions_only_for_bounded_archive_search(data):
    with pytest.raises(ValidationError):
        mail_search.Search.model_validate(dict(scope="archive", q="", conditions=CONDITIONS) | data)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 8, 12, tzinfo=UTC).astimezone(tz)


def test_dst_and_reusable_filters(monkeypatch):
    monkeypatch.setattr(search_conditions, "datetime", Clock)
    query = SavedQuery(scope="archive", q="", conditions=dict(period="today", timezone="America/New_York"))
    start, end = query.conditions.window
    assert start == datetime(2026, 3, 8, 5, tzinfo=UTC) and end - start == timedelta(hours=23)
    assert query.model_dump()["conditions"] == dict(period="today", timezone="America/New_York", sender="", clip=False)


@pytest.mark.asyncio
async def test_sender_period_attachments_html_and_cursor(panel, database, monkeypatch):
    monkeypatch.setattr(search_conditions, "datetime", Clock)
    start = datetime(2026, 3, 1, 21, tzinfo=UTC)  # 2 March in Moscow.
    end = start + timedelta(days=7)
    for i, overrides in enumerate([
        dict(received_at=start - timedelta(seconds=1)),
        dict(received_at=end),
        dict(attachments_metadata=[dict(filename="logo.png", content_id="logo")]),
        dict(archive_trashed_at=start),
        dict(sender="Игорь", body_text="Анна, ваше КП"),
        dict(body_html='<img title="КП">'),
        dict(attachments_metadata=[]),
        dict(body_html="<p>К<b>П</b> №1</p>"),
        dict(received_at=end - timedelta(seconds=1), body_text="КП №2"),
    ], 1):
        data = dict(id=i, message_id=f"<{i}@example.test>", sender="Анна <a@example.test>",
                    received_at=start, body_html="<p>КП</p>", attachments_metadata=[dict(filename="offer.pdf")])
        database.add(Email(**(data | overrides)))
    await database.commit()

    req = dict(scope="archive", q="кп", conditions=CONDITIONS, limit=1)
    response = await panel.post(SEARCH, json=req)
    assert response.status_code == 200
    page = response.json()
    assert [r["archive_id"] for r in page["results"]] == [9]
    assert page["results"][0]["has_attachments"]
    req["cursor"] = page["next_cursor"]
    assert req["cursor"]
    for change in (dict(period="today"), dict(sender="b@"), dict(clip=False), dict(timezone="UTC")):
        changed = await panel.post(SEARCH, json=req | {"conditions": CONDITIONS | change})
        assert changed.status_code == 409
    final = await panel.post(SEARCH, json=req | {"limit": 5})
    assert [r["archive_id"] for r in final.json()["results"]] == [8]
    assert final.json()["results"][0]["preview"] == "КП №1"
    assert final.json()["next_cursor"] is None

    for criteria, expected in [
        (CONDITIONS | {"period": "today"}, [9]),
        (CONDITIONS | {"sender": "%_"}, []),
        (CONDITIONS, [9, 8, 6]),
    ]:
        page = await panel.post(SEARCH, json=dict(scope="archive", q="", conditions=criteria))
        assert [r["archive_id"] for r in page.json()["results"]] == expected
