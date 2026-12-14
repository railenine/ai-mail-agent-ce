from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from src.api import panel_login
from src.db import Email, EmailReaderHeaders
from tests.test_compose_api import panel


@pytest.mark.asyncio
async def test_archive_contact_sources_and_owner_boundary(panel, monkeypatch):
    async with panel.sessions() as db:
        legacy = Email(message_id="legacy", sender='Alice <ch-one@example.test>',
                       recipients=['"Green, Charles" <ch-two@example.test>, ch-three@example.test'])
        recent = Email(message_id="new", sender="CH-ONE@example.test", recipients=[],
                       body_text="ch-body@example.test")
        trashed = Email(message_id="trash", sender="ch-trash@example.test", archive_trashed_at=datetime.now(UTC))
        db.add_all([legacy, recent, trashed])
        await db.flush()
        db.add(EmailReaderHeaders(email_id=recent.id, to_addresses=['Ольга <ch-four@example.test>'],
                                  cc_addresses=['"Smith, Gary" <ch-five@example.test>']))
        await db.commit()
    url = "http://localhost/api/workspace/recipient-suggestions"
    contacts = (await panel.http.get(url, params={"q": "cH-"})).json()["items"]
    assert contacts[0]["email"].lower() == "ch-one@example.test"
    assert {item["email"].lower() for item in contacts} == {
        f"ch-{n}@example.test" for n in ("one", "two", "three", "four", "five")}
    assert (await panel.http.get(url, params={"q":"ольг"})).json()["items"] == [
        {"name":"Ольга", "email":"ch-four@example.test"}]
    async with panel.sessions() as db:
        db.add(Email(message_id="next", sender="ch-next@example.test"))
        await db.commit()
    assert (await panel.http.get(url, params={"q":"ch-next"})).json()["items"] == [
        {"name":"", "email":"ch-next@example.test"}]
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda user, password: True)
    assert (await panel.http.get(url, params={"q":"ch"}, auth=("test", "test"))).status_code == 403
