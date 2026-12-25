from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import archive_move, workspace, workspace_move
from src.db import Email
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox, PhysicalArchiveFolder
from src.mail.message_marks import account_key
from src.mail.imap_move import IMAPMoveError, IMAPMoveResult
from test_archive_first_workspace import panel  # noqa: F401


@pytest.mark.asyncio
async def test_two_archive_moves_need_no_intermediate_scan(panel, monkeypatch):
    mail, sync, state, http, _, engine = panel
    app = http._transport.app
    app.include_router(archive_move.router, prefix="/workspace")
    monkeypatch.setattr(archive_move, "workspace_archive", state)
    original = mail.add("INBOX", 121, "source", 1)
    header, wire = mail.messages["INBOX"][121]
    sent_at = header.received_at - timedelta(days=2)
    mail.messages["INBOX"][121] = replace(header, sent_at=sent_at), wire
    await sync()
    sessions = async_sessionmaker(engine)
    async with sessions() as db:
        email_id = await db.scalar(select(EmailMailbox.email_id))

    @asynccontextmanager
    async def connected(**_):
        yield mail

    calls = []

    async def preview(_, *, anchor_folder, anchor_uidvalidity, anchor_uid, destination_folder):
        mail.selected = anchor_folder
        return {"destination_uidvalidity": mail.epochs[destination_folder], "complete": True, "rows": [{
            "folder": anchor_folder, "uid_validity": anchor_uidvalidity, "uid": anchor_uid,
            "state": "eligible", "subject": "synthetic", "sender": "owner@example.test", "date": "",
        }]}

    async def move(*, source_folder, source_uidvalidity, uid, destination_folder, expected_destination_uidvalidity,
                   include_sent):
        assert mail.epochs[source_folder] == source_uidvalidity
        assert mail.epochs[destination_folder] == expected_destination_uidvalidity
        header, raw = mail.messages[source_folder].pop(uid)
        next_uid = uid + 1
        mail.messages[destination_folder][next_uid] = replace(header, uid=next_uid), raw
        calls.append((source_folder, uid, destination_folder, next_uid))
        return IMAPMoveResult(expected_destination_uidvalidity, next_uid)

    monkeypatch.setattr(workspace, "imap_session", connected)
    monkeypatch.setattr(archive_move, "preview_message_move", preview)
    monkeypatch.setattr(mail, "move_message", move, raising=False)

    async def file(source, target):
        return await http.post(f"archive/{email_id}/move", json={"source_folder": source, "destination_folder": target})

    for source, target in [("INBOX", "Filed"), ("Filed", "Empty")]:
        reply = await file(source, target)
        assert reply.json() == {"status": "moved", "scope": "archive_and_imap"}
        assert state.snapshot.index is not None
        assert state.snapshot.index.sent_dates[email_id] == sent_at
        assert state.snapshot.coverage[source].total == 0
        assert state.snapshot.coverage[target].total == 1
        assert (await file(source, target)).json()["detail"]["code"] == "stale_source"
    assert calls == [("INBOX", 121, "Filed", 122), ("Filed", 122, "Empty", 123)]
    assert mail.messages["Empty"][123][1] == original

    # Changed identity, even with reused Message-ID/UID, is never filed.
    header, _ = mail.messages["Empty"][123]
    mail.messages["Empty"][123] = header, original + b"Different"
    assert (await file("Empty", "Filed")).json()["detail"]["code"] == "stale_source"
    mail.messages["Empty"][123] = header, original

    async def uncertain(**_):
        calls.append("uncertain")
        raise IMAPMoveError("move_uncertain")

    monkeypatch.setattr(mail, "move_message", uncertain)
    assert (await file("Empty", "Filed")).json()["detail"]["code"] == "outcome_unknown"
    assert (await file("Empty", "Filed")).json()["detail"]["code"] == "reconciliation_required"
    assert calls.count("uncertain") == 1
    async with sessions() as db:
        assert list(await db.scalars(select(ArchivedFolderMembership.folder))) == ["Empty"]

    del mail.messages["Empty"][123]
    await sync()
    assert (await file("Empty", "INBOX")).json() == {"status": "moved", "scope": "archive"}
    assert mail.messages["INBOX"] == {}
    async with sessions() as db:
        assert list(await db.scalars(select(ArchivedFolderMembership.folder))) == ["INBOX"]


@pytest_asyncio.fixture
async def checklist(panel, monkeypatch):
    mail, sync, state, http, _, engine = panel
    app = http._transport.app
    app.include_router(archive_move.router, prefix="/workspace")
    monkeypatch.setattr(archive_move, "workspace_archive", state)
    monkeypatch.setattr(archive_move, "archive_store", workspace_move.PreviewStore())
    monkeypatch.setattr(workspace_move, "store", workspace_move.PreviewStore())
    sessions = async_sessionmaker(engine)
    calls = []

    @app.middleware("http")
    async def owner(request, call_next):
        request.state.panel_cookie_authenticated = request.headers.get("x-owner") != "no"
        return await call_next(request)

    @asynccontextmanager
    async def connected(**_):
        yield mail

    async def listing():
        return [f'() "/" "{path}"'.encode() for path in mail.messages]

    async def examine(folder, **kwargs):
        return await mail.examine_folder(folder)

    async def search(uids=None, **kwargs):
        known = set(mail.messages[mail.selected])
        return known if uids is None else known & uids

    async def headers(uids):
        return [mail.messages[mail.selected][uid][0] for uid in uids]

    async def move(*, source_folder, source_uidvalidity, uid, destination_folder, expected_destination_uidvalidity,
                   include_sent):
        assert mail.epochs[source_folder] == source_uidvalidity
        assert mail.epochs[destination_folder] == expected_destination_uidvalidity
        assert include_sent == (source_folder == "Sent")
        calls.append((source_folder, uid))
        if source_folder == getattr(mail, "fail_on", None):
            raise IMAPMoveError("move_uncertain")
        header, raw = mail.messages[source_folder].pop(uid)
        next_uid = max(mail.messages[destination_folder], default=0) + 1
        mail.messages[destination_folder][next_uid] = replace(header, uid=next_uid), raw
        return IMAPMoveResult(expected_destination_uidvalidity, next_uid)

    monkeypatch.setattr(workspace, "imap_session", connected)
    mail.move_folder_listing = listing
    mail.examine_move_folder = examine
    mail.search_move_uids = search
    mail.fetch_move_headers = headers
    mail.move_message = move
    mail.add("INBOX", 1, "root", 1)
    mail.add("Filed", 2, "reply", 2, refs=("root",))
    for i, folder in enumerate(("Sent", "Trash"), 3):
        mail.messages[folder] = {}
        mail.epochs[folder] = 15
        mail.add(folder, i, folder.lower(), i, refs=("root",))
    async with sessions.begin() as db:
        db.add(PhysicalArchiveFolder(path="Local", delimiter="/"))
    await sync()
    root = next(iter(state.snapshot.index.by_folder["INBOX"].values()))
    anchor = {"email_id": root.id, "folder": "INBOX"}

    async def preview(target="Empty", **fields):
        return await http.post("archive/move/preview", json={
            "anchor": {**anchor, **fields}, "destination_folder": target,
        })

    async def confirm(plan, *folders, sent=False):
        ids = {row["folder"]: row["row_id"] for row in plan["rows"]}
        return await http.post("archive/move/confirm", json={
            "preview_id": plan["preview_id"], "selected_row_ids": [ids[k] for k in folders], "include_sent": sent,
        })

    return SimpleNamespace(preview=preview, confirm=confirm, calls=calls, sync=sync, mail=mail,
                           http=http, sessions=sessions, state=state, anchor=anchor)


@pytest.mark.asyncio
async def test_archive_checklist_exact_selection_and_one_time_sent_consent(checklist):
    c = checklist
    response = await c.preview()
    assert response.status_code == 200, response.text
    plan = response.json()
    assert {row["folder"]: row["state"] for row in plan["rows"]} == {
        "INBOX": "eligible", "Filed": "eligible", "Trash": "protected", "Sent": "sent_opt_in",
    }
    assert [row["folder"] for row in plan["rows"] if row["is_anchor"]] == ["INBOX"]
    assert all(r["scope"] == "archive_and_imap" and "uid" not in r and "path" not in r for r in plan["rows"])
    assert not c.calls
    assert (await c.confirm(plan, "Sent")).status_code == 422
    assert (await c.confirm(plan, "Sent", sent=True)).status_code == 409
    for selection in (("Trash",), ("INBOX", "INBOX")):
        assert (await c.confirm((await c.preview()).json(), *selection, sent=True)).status_code == 422
    assert not c.calls
    plan = (await c.preview()).json()
    done = await c.confirm(plan, "INBOX", "Sent", sent=True)
    assert done.status_code == 200, done.text
    assert [r["status"] for r in done.json()["results"]] == ["moved", "moved"]
    assert (await c.confirm(plan, "INBOX")).status_code == 409
    assert c.calls == [("INBOX", 1), ("Sent", 3)]
    assert len(c.state.snapshot.index.by_folder["Empty"]) == 2
    assert c.mail.messages["Trash"] and c.mail.messages["Filed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["read", "flag"])
async def test_archive_checklist_move_one_after_badge_changed(checklist, event):
    c = checklist
    plan = (await c.preview()).json()
    if event == "read":
        c.state.read_changed(c.anchor["email_id"], {"INBOX"})
    else:
        c.state.follow_up_changed(c.anchor["email_id"])
    result = await c.confirm(plan, "INBOX")
    assert result.status_code == 200, result.text
    assert [r["status"] for r in result.json()["results"]] == ["moved"]
    assert c.calls == [("INBOX", 1)]
    assert c.anchor["email_id"] in c.state.snapshot.index.by_folder["Empty"]
    assert c.anchor["email_id"] not in c.state.snapshot.index.by_folder.get("INBOX", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["partial", "grouping", "title", "alias", "identity"])
async def test_archive_checklist_context_still_required(checklist, monkeypatch, change):
    c = checklist
    plan = (await c.preview()).json()
    c.state.read_changed(c.anchor["email_id"], {"INBOX"})
    if change == "alias":
        locations = c.state.snapshot.index.locations[c.anchor["email_id"]]
        locations.append(SimpleNamespace(folder="Filed", uid_validity=6, uid=58))
    elif change == "identity":
        headers = c.state.snapshot.index.title_headers
        key = c.anchor["email_id"]
        headers[key] = replace(headers[key], message_id="<changed@example.test>")
    else:
        original = workspace.indexed_branch

        async def changed(*args):
            ids, partial, version, name, revision = await original(*args)
            return (ids, not partial if change == "partial" else partial, version,
                    "New" if change == "title" else name, revision + int(change == "grouping"))

        monkeypatch.setattr(workspace, "indexed_branch", changed)
    result = await c.confirm(plan, "INBOX")
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "stale_source"
    assert not c.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "account", "epoch", "folder", "uid"])
async def test_archive_checklist_imap_only_destination_uid(checklist, mismatch):
    c = checklist
    c.mail.add("Empty", 6, "purged-from-archive", 5)
    async with c.sessions.begin() as db:
        db.add(ExcludedMailbox(account=account_key() if mismatch != "account" else "other",
                               folder="Empty" if mismatch != "folder" else "Filed",
                               uid_validity=c.mail.epochs["Empty"] + int(mismatch == "epoch"),
                               uid=6 if mismatch != "uid" else 7, is_read=False))
    plan = (await c.preview()).json()
    result = await c.confirm(plan, "INBOX")
    if mismatch:
        assert result.status_code == 409, result.text
        assert result.json()["detail"]["code"] == "stale_destination"
        assert not c.calls
    else:
        assert result.status_code == 200, result.text
        assert [r["status"] for r in result.json()["results"]] == ["moved"]
        assert c.calls == [("INBOX", 1)]
        assert set(c.mail.messages["Empty"]) == {6, 7}
        assert set(c.state.snapshot.index.by_folder["Empty"]) == {c.anchor["email_id"]}


@pytest.mark.asyncio
async def test_archive_checklist_local_destination_never_moves_live_copy(checklist):
    c = checklist
    del c.mail.messages["INBOX"][1]
    await c.sync()
    plan = (await c.preview("Local")).json()
    root, = [r for r in plan["rows"] if r["is_anchor"]]
    assert root["scope"] == "archive" and root["state"] == "eligible"
    assert all(r["state"] == "protected" for r in plan["rows"] if not r["is_anchor"])
    result = await c.confirm(plan, "INBOX")
    assert result.json()["results"] == [{"row_id": root["row_id"], "scope": "archive", "status": "moved"}]
    assert not c.calls
    async with c.sessions() as db:
        assert await db.get(ArchivedFolderMembership, (c.anchor["email_id"], "Local"))
        assert await db.get(ArchivedFolderMembership, (c.anchor["email_id"], "INBOX")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    "new_reply", "stale_uid", "destination", "trashed", "already_filed", "expired", "corrupted_file",
])
async def test_archive_checklist_stale_selection_never_moves_an_earlier_row(checklist, change):
    c = checklist
    plan = (await c.preview()).json()
    if change == "new_reply":
        c.mail.add("Filed", 5, "extra", 5, refs=("root",))
        await c.sync()
    elif change == "stale_uid":
        del c.mail.messages["Filed"][2]
    elif change == "destination":
        c.mail.add("Empty", 6, "external", 5)
    elif change == "expired":
        archive_move.archive_store.plans[plan["preview_id"]].deadline = 0
    elif change == "corrupted_file":
        reply = next(iter(c.state.snapshot.index.by_folder["Filed"].values()))
        Path(reply.raw_archive_path).write_bytes(b"damaged synthetic archive")
    else:
        async with c.sessions.begin() as db:
            if change == "trashed":
                email = await db.get(Email, c.anchor["email_id"])
                email.archive_trashed_at = email.received_at
            else:
                db.add(ArchivedFolderMembership(email_id=c.anchor["email_id"], folder="Empty"))
    response = await c.confirm(plan, "INBOX", "Filed")
    assert response.status_code == 409, response.text
    assert not c.calls


@pytest.mark.asyncio
async def test_archive_checklist_offline_before_first_write(checklist, monkeypatch):
    @asynccontextmanager
    async def offline():
        raise HTTPException(503, detail="IMAP folder data is unavailable")
        yield

    plan = (await checklist.preview()).json()
    monkeypatch.setattr(workspace, "imap_session", offline)
    response = await checklist.confirm(plan, "INBOX")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "imap_unavailable"
    assert not checklist.calls


@pytest.mark.asyncio
async def test_archive_checklist_partial_unknown_stops_before_later_writes(checklist):
    c = checklist
    c.mail.fail_on = "Filed"
    plan = (await c.preview()).json()
    done = await c.confirm(plan, "INBOX", "Filed", "Sent", sent=True)
    assert done.status_code == 200, done.text
    assert [r["status"] for r in done.json()["results"]] == ["moved", "unknown", "not_attempted"]
    assert c.calls == [("INBOX", 1), ("Filed", 2)]
    assert c.mail.messages["Sent"] and c.mail.messages["Filed"]
    assert len(c.state.snapshot.index.by_folder["Empty"]) == 1
    review = (await c.preview(folder="Empty", target="INBOX")).json()
    uncertain = next(r for r in review["rows"] if r["folder"] == "Filed")
    assert uncertain["state"] == "protected"
    assert (await c.confirm(review, "Filed")).status_code == 422


@pytest.mark.asyncio
async def test_archive_checklist_mixed_scope_and_already_at_destination(checklist):
    c = checklist
    del c.mail.messages["INBOX"][1]
    c.mail.add("Empty", 6, "filed", 5, refs=("root",))
    await c.sync()
    plan = (await c.preview()).json()
    present, = [r for r in plan["rows"] if r["folder"] == "Empty"]
    assert present["state"] == "already_at_destination"
    result = await c.confirm(plan, "INBOX", "Filed")
    assert result.status_code == 200, result.text
    assert [(r["scope"], r["status"]) for r in result.json()["results"]] == [
        ("archive", "moved"), ("archive_and_imap", "moved"),
    ]
    assert c.calls == [("Filed", 2)]
    assert len(c.mail.messages["Empty"]) == 2
    assert len(c.state.snapshot.index.by_folder["Empty"]) == 3


@pytest.mark.asyncio
async def test_archive_checklist_rejects_protected_folder_stale_anchor_and_anonymous_access(checklist):
    c = checklist
    assert (await c.preview("Trash")).status_code == 403
    assert (await c.preview("INBOX")).status_code == 422
    assert (await c.preview(archive_revision="stale")).status_code == 409
    assert (await c.preview(folder="Empty")).status_code == 409
    c.http.headers["x-owner"] = "no"
    assert (await c.preview()).status_code == 403
    assert not c.calls


@pytest.mark.asyncio
async def test_exact_message_preview_ignores_thread_size_limit(checklist, monkeypatch):
    from src.api import workspace_move
    c = checklist
    monkeypatch.setattr(workspace_move, "MAX_PREVIEW_ROWS", 2)
    assert (await c.preview()).status_code == 409
    response = await c.http.post("archive/move/preview", json={
        "scope": "message", "anchor": c.anchor, "destination_folder": "Empty",
    })
    plan = response.json()
    assert [r["folder"] for r in plan["rows"]] == ["INBOX"]
    assert (await c.confirm(plan, "INBOX")).status_code == 200
    assert c.calls == [("INBOX", 1)]
