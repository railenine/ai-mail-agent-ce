"""C4. No project, private note, or evidence can be supplied by an unrelated context."""
from unittest.mock import AsyncMock
import json

import pytest

from src.api import context_analysis, panel_login
from src.db import AgentFolder
from test_folder_threading import panel  # noqa: F401
from test_mail_context import add_message

pytestmark = pytest.mark.asyncio


async def prepare(panel, virtual=False):
    http, sessions = panel
    async with sessions.begin() as db:
        await add_message(db, 1, subject="Shipment", body_text="The offer is valid until Friday.")
        await add_message(db, 2, subject="Other", body_text="UNRELATED", date=4)
        await add_message(db, 3, subject="Reply", body_text="Follow-up",
                          imap_identifiers=["<1@example.test>"], date=5)
        if virtual:
            db.add(AgentFolder(id=1, name="Only sender 1", match="all", flatten_threads=True, filters=[
                {"field": "sender", "operator": "contains", "value": "private1@"}]))
    params = {"name": "Shipment", "add": 1}
    if virtual:
        params["agent_folder_id"] = 1
    response = await http.post("projects/save", json=params)
    assert response.status_code == 200, response.text
    key = response.json()["id"]
    details = (await http.post("projects/detail", json={"id": key})).json()
    return dict(id=key, revision=details["revision"], question="Friday?"), details


def result(uid=1, quote="valid until Friday"):
    return {"text": "Срок предложения", "sources": [{"id": uid, "quote": quote}]}


async def test_evidence_and_private_consent(panel, monkeypatch):
    http, _ = panel
    body, data = await prepare(panel)
    assert set(data["ids"]) == {1, 3}
    mock = AsyncMock(return_value=json.dumps({"items": [result(), result(2), result(1, "wrong")]}))
    monkeypatch.setattr(context_analysis, "ask_context", mock)

    async def note(uid):
        reply = await http.post("personal", json=dict(kind="note", scope="message", ids=[uid], text="Only me"))
        assert reply.status_code == 200, reply.text
        return {key: reply.json()[key] for key in ["id", "version"]}

    local, other = await note(1), await note(2)
    for payload in [dict(body, note=other), dict(body, note=dict(local, version=2)), dict(body, revision="stale")]:
        assert (await http.post("projects/ask", json=payload)).status_code == 409
    for extra in [{"ids":[2]}, {"note":{"text":"arbitrary"}}, {"previous":["extra"]*4}]:
        assert (await http.post("projects/ask", json=body | extra)).status_code == 422
    mock.assert_not_awaited()
    response = await http.post("projects/ask", json=body)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    answer = response.json()
    assert len(answer["items"]) == 1 and answer["unverified"] == 2
    sent = mock.await_args.args[2]
    assert "note" not in sent and "Only me" not in str(sent) and "UNRELATED" not in str(sent)
    assert {m["id"] for m in sent["messages"]} == {1, 3}
    assert (await http.post("projects/ask", json=dict(body, note=local))).status_code == 200
    assert mock.await_args.args[2]["note"] == "Only me"
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.post("projects/ask", json=body)).status_code == 401


async def test_current_virtual_group_and_exclusion_during_completion(panel, monkeypatch):
    http, _ = panel
    body, data = await prepare(panel, virtual=True)
    assert data["ids"] == [1] and data["threads"][0]["agent_folder_id"] == 1
    assert (await http.post("projects/save", json=dict(name="Bad", add=1, agent_folder_id=1,
                                                       folder_path="INBOX"))).status_code == 422

    async def complete(_request, _prompt, payload):
        assert [x["id"] for x in payload["messages"]] == [1]
        assert (await http.post("projects/save", json=dict(id=body["id"], version=1, remove=1))).status_code == 200
        return json.dumps({"items":[result()]})

    monkeypatch.setattr(context_analysis, "ask_context", complete)
    assert (await http.post("projects/ask", json=body)).status_code == 409
    assert (await http.post("projects/ask", json=body)).status_code == 409
