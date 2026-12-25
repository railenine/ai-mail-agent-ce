import asyncio
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.api import compose, panel_login
from src.config import settings
from src.mail.compose_service import prepare_outgoing
from test_compose_api import open_draft, panel  # noqa: F401


async def new(panel, key=None):
    response = await panel.http.post("new", json={"request_id": key or str(uuid4())})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_standalone_restore_list_delete_and_owner(panel, monkeypatch):
    key = str(uuid4())
    first, repeated = await asyncio.gather(new(panel, key), new(panel, key))
    assert first == repeated
    assert first["mode"] == "new" and first["source"] is None
    assert first["to"] == first["cc"] == [] and first["subject"] == first["body"] == ""
    second = await new(panel)
    await open_draft(panel)
    fields = dict(to=["one@example.test"], cc=["two@example.test"], subject="Project", body="Text", version=1)
    edited = (await panel.http.put(first["id"], json=fields)).json()
    assert edited["version"] == 2 and edited["cc"] == fields["cc"]
    assert (await panel.http.put(first["id"], json=fields)).status_code == 409
    assert (await panel.http.get(first["id"])).json() == edited
    listing = (await panel.http.get("new", params={"limit": 1})).json()
    assert listing["has_more"]
    summary, = listing["drafts"]
    assert summary["id"] == edited["id"] and summary["subject"] == "Project" and "body" not in summary
    last = (await panel.http.get("new", params={"offset": 1, "limit": 1})).json()
    assert not last["has_more"] and last["drafts"][0]["id"] == second["id"]
    lookup = (await panel.http.post("lookup", json={"sources": [{"archive_id": 1}]})).json()
    assert [row["mode"] for row in lookup["drafts"]] == ["reply"]
    with monkeypatch.context() as other:
        other.setattr(settings, "app_auth_username", "different-owner")
        assert (await panel.http.get("new")).json()["drafts"] == []
        assert (await panel.http.get(edited["id"])).status_code == 404
        assert (await new(panel, key))["id"] != edited["id"]
    assert (await panel.http.delete(first["id"], params={"version": 1})).status_code == 409
    assert (await panel.http.delete(first["id"], params={"version": 2})).status_code == 204
    assert (await panel.http.get(first["id"])).status_code == 404


@pytest.mark.asyncio
async def test_all_modes_picker_paginates_owner_drafts_and_resumes_by_id(panel, monkeypatch):
    original = await new(panel)
    modes = ("reply", "reply_all", "forward")
    drafts = [original, *[await open_draft(panel, mode) for mode in modes]]
    assert [row["id"] for row in (await panel.http.get("new")).json()["drafts"]] == [original["id"]]
    picker = "new?all_modes=true&limit=2"
    first = (await panel.http.get(picker)).json()
    last = (await panel.http.get(picker + "&offset=2")).json()
    assert first["has_more"] and not last["has_more"]
    rows = first["drafts"] + last["drafts"]
    assert len(rows) == 4
    assert {row["mode"]: row["id"] for row in rows} == {d["mode"]: d["id"] for d in drafts}
    for row in rows:
        assert set(row) == {"id", "mode", "subject", "to", "status", "error", "updated_at", "version"}
        restored = (await panel.http.get(row["id"])).json()
        assert restored in drafts
    async with panel.sessions() as db:
        for draft, status in zip(drafts, ("sent", "unknown_closed", "unknown", "copy_pending")):
            row = await db.get(compose.ComposeDraft, draft["id"])
            row.status = status
        await db.commit()
    pending = (await panel.http.get(picker)).json()
    assert not pending["has_more"]
    assert {d["status"] for d in pending["drafts"]} == {"unknown", "copy_pending"}
    monkeypatch.setattr(settings, "app_auth_username", "different-owner")
    assert (await panel.http.get(picker)).json() == {"drafts": [], "has_more": False}
    assert (await panel.http.get(drafts[-1]["id"])).status_code == 404


@pytest.mark.asyncio
async def test_new_delivery_uses_no_source_and_retries_only_the_sent_copy(panel, monkeypatch):
    monkeypatch.setattr(compose.service, "prepare_outgoing", prepare_outgoing)
    original = AsyncMock(side_effect=AssertionError("a standalone draft has no source message"))
    monkeypatch.setattr(compose.service, "_original", original)
    key = str(uuid4())
    draft = await new(panel, key)
    endpoint = draft["id"]
    assert (await panel.http.post(endpoint + "/send", json={"version": 1})).status_code == 422
    fields = dict(version=1, to=["to@example.test"], cc=["cc@example.test"], bcc=["bcc@example.test"],
                  body="Новый текст", subject="Отдельная тема")
    saved = (await panel.http.put(endpoint, json=fields)).json()
    panel.copy.side_effect = [compose.service.CopyPending(), "Sent"]
    pending = (await panel.http.post(endpoint + "/send", json={"version": saved["version"]})).json()
    assert pending["status"] == "copy_pending"
    assert (await panel.http.get("new")).json()["drafts"][0]["status"] == "copy_pending"
    receipt = (await panel.http.post(endpoint + "/retry-copy", json={"version": pending["version"]})).json()
    assert receipt["status"] == "sent" and receipt["sent_folder"] == "Sent"
    assert (await panel.http.post(endpoint + "/send", json={"version": saved["version"]})).json() == receipt
    assert (await new(panel, key)) == receipt
    assert (await panel.http.get("new")).json() == {"drafts": [], "has_more": False}
    panel.deliver.assert_awaited_once()
    raw, recipients = panel.deliver.await_args.args
    assert recipients == [*fields["to"], *fields["cc"], *fields["bcc"]]
    outgoing = BytesParser(policy=policy.default).parsebytes(raw)
    assert outgoing["Message-ID"] == receipt["message_id"] and outgoing["Subject"] == fields["subject"]
    assert outgoing.get_content().strip() == fields["body"]
    assert all(header not in outgoing for header in ("In-Reply-To", "References", "Bcc"))
    assert panel.copy.await_args_list[0].args[2] == raw == panel.copy.await_args_list[1].args[2]
    original.assert_not_awaited()


@pytest.mark.asyncio
async def test_standalone_endpoints_require_owner_panel_session(panel, monkeypatch):
    assert (await panel.http.post("new", json={"request_id": "invalid"})).status_code == 422
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await panel.http.post("new", json={"request_id": str(uuid4())})).status_code == 401
    assert (await panel.http.get("new")).status_code == 401
    assert (await panel.http.get("new?all_modes=true")).status_code == 401
