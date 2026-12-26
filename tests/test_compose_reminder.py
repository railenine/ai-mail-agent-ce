"""Verify reminders against isolated sent receipts and real MIME serialization."""
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import pytest

from src.config import settings
from src.db import ComposeDraft, ReplyWait
from src.mail.compose_service import prepare_draft_copy, prepare_outgoing
from test_compose_api import panel  # noqa: F401
from test_wait_reply import sent


@pytest.mark.asyncio
async def test_reminder_uses_only_recorded_recipient_and_message_id(panel):
    original = await sent(panel, subject="Re: Offer <b>test</b>")
    mid = original["message_id"]
    request = {"request_id": str(uuid4()), "reminder_for": mid}
    response = await panel.http.post("new", json=request)
    assert response.status_code == 200
    draft = response.json()
    assert draft["status"] == "draft" and draft["source"] is None
    assert draft["to"] == ["cc@example.test"] and draft["cc"] == draft["bcc"] == []
    assert draft["subject"] == original["subject"]
    assert original["subject"] in draft["body"] and "<b>" not in draft["body_html"]
    assert not draft["wait_email"] and not draft["wait_date"]
    assert (await panel.http.post("new", json={"request_id": request["request_id"]})).status_code == 409
    updated = (await panel.http.put(draft["id"], json={
        "to": draft["to"], "version": draft["version"], "subject": "New title",
        "body": "Changed reminder", "plain_text": True,
    })).json()
    assert updated["body"] == "Changed reminder"
    assert (await panel.http.post("new", json=request)).json() == updated
    async with panel.sessions() as db:
        row = await db.get(ComposeDraft, draft["id"])
        outgoing, recipients = await prepare_outgoing(db, row, "<reminder@example.test>")
        copy = await prepare_draft_copy(db, row, "<copy@example.test>")
        assert recipients == draft["to"]
        for raw in (outgoing, copy):
            mime = BytesParser(policy=policy.default).parsebytes(raw)
            assert str(mime["In-Reply-To"]) == str(mime["References"]) == mid
            assert not mime["Cc"] and not mime["Bcc"]
            assert "Changed reminder" in mime.get_body(preferencelist=("plain",)).get_content()
    assert panel.deliver.await_count == 1


@pytest.mark.asyncio
async def test_reminder_requires_active_wait_and_same_owner(panel, monkeypatch):
    original = await sent(panel)
    data = {"request_id": str(uuid4()), "reminder_for": original["message_id"]}
    foreign = {**data, "reminder_for": "<other@example.test>"}
    assert (await panel.http.post("new", json=foreign)).status_code == 404
    assert (await panel.http.post("new", json={**data, "reminder_for": "bad\nid"})).status_code == 422
    with monkeypatch.context() as other:
        other.setattr(settings, "app_auth_username", "other-owner")
        assert (await panel.http.post("new", json=data)).status_code == 404
    async with panel.sessions() as db:
        wait = await db.get(ReplyWait, original["message_id"])
        wait.ended_at = datetime.now(UTC)
        await db.commit()
    assert (await panel.http.post("new", json=data)).status_code == 404
    assert panel.deliver.await_count == 1
