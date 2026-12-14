import asyncio
import json

import httpx
import pytest

from src.config import settings
from src.mail.events import MailEvents, mail_events
from src.main import app


@pytest.mark.asyncio
async def test_missed_and_coalesced_events_match_revision_endpoint(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    path = "/api/workspace/events/revision"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        initial = await client.get(path)
        assert initial.status_code == 200 and initial.headers["Cache-Control"] == "no-store"
        assert initial.json() == {"revision": mail_events.revision}
        assert MailEvents().revision != mail_events.revision
        mail_events.changed()
        current = (await client.get(path)).json()
        assert current != initial.json()
        stream = mail_events.stream()
        try:
            assert json.loads((await anext(stream)).split("data: ")[1]) == current
            mail_events.changed()
            mail_events.changed()
            latest = await asyncio.wait_for(anext(stream), 1)
            assert json.loads(latest.split("data: ")[1]) == (await client.get(path)).json() != current
        finally:
            await stream.aclose()
        monkeypatch.setattr(settings, "app_auth_enabled", True)
        assert (await client.get(path)).status_code == 401
