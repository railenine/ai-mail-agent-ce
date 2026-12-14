from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import folder_threading, related_threads
from src.db import ArchivedFolderMembership, Email
from src.mail import related_search
from test_archive_first_workspace import panel  # noqa: F401


PROPOSED = {"name": "Поставка N-24", "match": "all",
            "filters": [{"field": "subject", "operator": "contains", "value": "N-24"}]}
EXISTING = {"name": "Invoices", "match": "any",
            "filters": [{"field": "subject", "operator": "contains", "value": "Invoice"}]}
FOLDER = {"path": "INBOX"}


@pytest_asyncio.fixture
async def related_panel(panel, monkeypatch):
    mail, sync, state, http, calls, engine = panel
    app = http._transport.app
    app.include_router(folder_threading.router, prefix="/workspace")
    app.include_router(related_threads.router, prefix="/workspace")
    monkeypatch.setattr(folder_threading, "workspace_archive", state)

    @app.middleware("http")
    async def session(request, call_next):
        request.state.panel_cookie_authenticated = request.cookies.get("test_owner") == "yes"
        return await call_next(request)

    http.cookies.set("test_owner", "yes")
    mail.add("INBOX", 1, "request", 1, topic="Order N-24")
    mail.add("Empty", 2, "reply", 2, refs=("request",), topic="Port availability")
    mail.add("Filed", 3, "booking", 3, topic="Booking N-24")
    mail.add("Filed", 4, "receipt", 4, refs=("booking",), topic="Payment received")
    mail.add("INBOX", 5, "invoice", 5, topic="Invoice 330")
    await sync()
    sessions = async_sessionmaker(engine)
    async with sessions() as db:
        ids = {message_id.split("@")[0].strip("<"): email_id
               for email_id, message_id in await db.execute(select(Email.id, Email.message_id))}
    hermes = AsyncMock(return_value=(PROPOSED, "Обе переписки относятся к поставке N-24.", [ids["booking"]]))
    monkeypatch.setattr(related_search, "propose_rule", hermes)
    yield http, ids, hermes, mail, sync, sessions
    assert not calls


def confirmation(proposal):
    return {key: proposal[key] for key in ("path", "rule", "token")}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "separate", "rules"])
async def test_confirmed_group_matches_exact_preview_across_folders_and_preserves_mode(related_panel, mode):
    http, ids, hermes, *_ = related_panel
    before = {"mode": mode, "rules": [EXISTING] if mode == "rules" else [], "revision": 0}
    initial = await http.put("folder-threading", params=FOLDER, json=before)
    assert initial.status_code == 200
    config = initial.json()
    # In normal/rules mode the selected reply is in Empty while the reader is open from INBOX.
    selected = ids["request" if mode == "separate" else "reply"]
    route = f"archive/{selected}/related"
    response = await http.post(route, json={"thread_anchor": ids["request"], **FOLDER})
    assert response.status_code == 200, response.text
    data = response.json()
    proposal = data["proposal"]
    assert data["reason"] and proposal["path"] == "INBOX"
    assert set(proposal["current_ids"]) == ({ids["request"]} if mode == "separate" else {ids["request"], ids["reply"]})
    assert proposal["evidence_ids"] == [ids["booking"]]
    preview_ids = {row["archive_id"] for row in proposal["messages"]}
    assert preview_ids == {ids[key] for key in ("request", "reply", "booking", "receipt")}
    assert {row["folder"] for row in proposal["messages"]} == {"INBOX", "Empty", "Filed"}
    assert (await http.get("folder-threading", params=FOLDER)).json() == config

    saved = await http.post(route + "/confirm", json=confirmation(proposal))
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["path"] == proposal["path"] and result["revision"] == config["revision"] + 1
    after = (await http.get("folder-threading", params=FOLDER)).json()
    assert after["mode"] == mode and after["rules"][:-1] == before["rules"]
    assert after["rules"][-1]["whole_thread"] is True
    listing = (await http.get("folders/threads", params={**FOLDER, "archive_first": "true"})).json()
    assert any(row["subject"] == PROPOSED["name"] and row["message_count"] == len(preview_ids)
               for row in listing["threads"])
    detail = await http.get("archive/thread", params={**FOLDER, "email_id": result["anchor_id"]})
    assert {row["archive_id"] for row in detail.json()["messages"]} == preview_ids
    assert (await http.get("folder-threading", params={"path": "Filed"})).json()["rules"] == []
    assert (await http.post(route + "/confirm", json=confirmation(proposal))).status_code == 409
    assert (await http.get("folder-threading", params=FOLDER)).json() == after
    hermes.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["membership", "revision", "token", "rule"])
async def test_confirmation_rejects_stale_or_altered_preview(related_panel, changed):
    http, ids, _, mail, sync, _ = related_panel
    route = f"archive/{ids['request']}/related"
    found = await http.post(route, json={})
    assert found.status_code == 200, found.text
    body = confirmation(found.json()["proposal"])
    if changed == "membership":
        mail.add("Filed", 9, "later", 9, topic="More about N-24")
        await sync()
    elif changed == "revision":
        assert (await http.put("folder-threading", params=FOLDER,
                               json={"mode": "rules", "rules": [EXISTING], "revision": 0})).status_code == 200
    elif changed == "token":
        body["token"] = ("b" if body["token"][0] == "a" else "a") + body["token"][1:]
    else:
        body["rule"] = {**body["rule"], "name": "Changed group"}
    before = (await http.get("folder-threading", params=FOLDER)).json()
    rejected = await http.post(route + "/confirm", json=body)
    assert rejected.status_code == 409, rejected.text
    assert (await http.get("folder-threading", params=FOLDER)).json() == before


@pytest.mark.asyncio
async def test_absence_of_proposal_and_owner_session(related_panel):
    http, ids, hermes, *_ = related_panel
    route = f"archive/{ids['request']}/related"
    hermes.return_value = None
    response = await http.post(route, json={})
    assert response.status_code == 200 and response.json()["proposal"] is None and response.json()["reason"]
    assert (await http.get("folder-threading", params=FOLDER)).json()["revision"] == 0
    http.cookies.clear()
    assert (await http.post(route, json={})).status_code == 403
    assert (await http.post(route + "/confirm", json={"path": "INBOX", "rule": PROPOSED, "token": "x"*64})).status_code == 403
    hermes.assert_awaited_once()


@pytest.mark.asyncio
async def test_expand_confirmed_group_preserves_name_existing_members_and_unrelated_rules(related_panel):
    http, ids, hermes, mail, sync, sessions = related_panel
    config = {"mode": "rules", "rules": [EXISTING], "revision": 0}
    assert (await http.put("folder-threading", params=FOLDER, json=config)).status_code == 200
    route = f"archive/{ids['request']}/related"
    preview = (await http.post(route, json=FOLDER)).json()["proposal"]
    first = await http.post(route + "/confirm", json=confirmation(preview))
    assert first.status_code == 200
    # "Payment" occurs in one reply in the existing group and in the new, separate correspondence.
    mail.add("Filed", 10, "new-payment", 10, topic="Payment tracking")
    await sync()
    async with sessions() as db:
        new_id = await db.scalar(select(Email.id).where(Email.subject == "Payment tracking"))
    additional = {"field": "subject", "operator": "contains", "value": "Payment"}
    hermes.return_value = ({"name": "Payment tracking", "match": "all", "filters": [additional]},
                           "Письма содержат признаки одной оплаты.", [new_id])
    second = await http.post(route, json={**FOLDER, "thread_anchor": first.json()["anchor_id"]})
    assert second.status_code == 200, second.text
    expanded = second.json()["proposal"]
    expected = {m["archive_id"] for m in preview["messages"]} | {new_id}
    assert expanded and {m["archive_id"] for m in expanded["messages"]} == expected
    assert expanded["rule"]["name"] == PROPOSED["name"] and expanded["rule"]["match"] == "any"
    assert len(expanded["rule"]["filters"]) == 2
    assert all(condition in expanded["rule"]["filters"] for condition in [PROPOSED["filters"][0], additional])
    saved = await http.post(route + "/confirm", json=confirmation(expanded))
    assert saved.status_code == 200 and saved.json()["revision"] == first.json()["revision"] + 1
    config = (await http.get("folder-threading", params=FOLDER)).json()
    assert config["rules"] == [EXISTING, expanded["rule"]]
    detail = await http.get("archive/thread", params={**FOLDER, "email_id": saved.json()["anchor_id"]})
    assert {m["archive_id"] for m in detail.json()["messages"]} == expected


@pytest.mark.asyncio
async def test_confirmation_during_partial_sync_rejects_an_unpublished_matching_message(related_panel):
    http, ids, _, _, _, sessions = related_panel
    route = f"archive/{ids['request']}/related"
    proposed = await http.post(route, json=FOLDER)
    assert proposed.status_code == 200
    async with sessions() as db:
        row = Email(message_id="<partial-sync@example.test>", sender="fixture@example.test",
                    subject="New document N-24", raw_archive_path="fixture.eml")
        db.add(row)
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=row.id, folder="Filed"))
        await db.commit()
    response = await http.post(route + "/confirm", json=confirmation(proposed.json()["proposal"]))
    assert response.status_code == 409, response.text
    assert (await http.get("folder-threading", params=FOLDER)).json()["revision"] == 0
