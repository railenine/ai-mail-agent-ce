import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import compose, panel_login
from src.config import settings
from src.db import ComposeDraft, Email, get_db, get_engine, init_db
from src.main import app


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///" + str(tmp_path / "compose.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "smtp_from_address", "owner@example.test")
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))
    await init_db(engine)
    async with sessions() as db:
        db.add(Email(message_id="<original@example.test>", sender="source@example.test"))
        await db.commit()

    async def open_session():
        async with sessions() as db:
            yield db

    async def source(db, source, mode):
        return dict(to=["source@example.test"], cc=[], bcc=[], subject="Re: subject", body="",
                    attachments=[dict(id=2, name="source.txt", size=5)] if mode == "forward" else [],
                    source={**compose.service.normalize_source(source), "sha256": "0"*64})

    async def outgoing(db, row, message_id):
        return (message_id + "\n" + row.body).encode(), row.to

    deliver = AsyncMock()
    copy = AsyncMock(return_value="Sent")
    monkeypatch.setattr(compose.service, "load_source", source)
    monkeypatch.setattr(compose.service, "prepare_outgoing", outgoing)
    monkeypatch.setattr(compose.service, "deliver", deliver, raising=False)
    monkeypatch.setattr(compose.service, "store_sent", copy, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_db, open_session)
    monkeypatch.setattr(app.state, "archive_wakeup", asyncio.Event(), raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost/api/workspace/compose/",
        headers={"sec-fetch-site": "same-origin"},
    ) as client:
        try:
            yield SimpleNamespace(http=client, sessions=sessions, deliver=deliver, copy=copy)
        finally:
            await engine.dispose()


async def open_draft(panel, mode="reply"):
    response = await panel.http.post("open", json={"source": {"archive_id": 1}, "mode": mode})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_compose_restore_conflict_delete_and_owner(panel, monkeypatch):
    first, other = await asyncio.gather(open_draft(panel, "forward"), open_draft(panel, "forward"))
    assert first["id"] == other["id"] and first["attachment_ids"] == [2]
    endpoint = first["id"]
    fields = dict(to=["a@example.test"], cc=[], bcc=[], subject="changed", body="Draft", version=1,
                  attachment_ids=[])
    assert (await panel.http.put(endpoint, json={**fields, "attachment_ids": [99]})).status_code == 422
    assert (await panel.http.put(endpoint, json=fields)).json()["version"] == 2
    assert (await panel.http.put(endpoint, json=fields)).status_code == 409
    draft = (await panel.http.get(endpoint)).json()
    assert draft["body"] == "Draft" and draft["attachment_ids"] == [] and draft["attachments"][0]["id"] == 2
    lookup = {"sources": [{"archive_id": 2}, {"archive_id": 1}]}
    assert (await panel.http.post("lookup", json=lookup)).json()["drafts"] == [{**draft, "source_index": 1}]
    assert (await panel.http.delete(endpoint, params={"version": 1})).status_code == 409
    with monkeypatch.context() as owner_change:
        owner_change.setattr(settings, "app_auth_username", "other-owner")
        assert (await panel.http.get(endpoint)).status_code == 404
        assert (await panel.http.get(endpoint + "/status")).status_code == 404
        assert (await panel.http.post("lookup", json=lookup)).json()["drafts"] == []
    assert (await panel.http.delete(endpoint, params={"version": 2})).status_code == 204
    assert (await panel.http.get(endpoint)).status_code == 404


@pytest.mark.asyncio
async def test_double_click_and_receipt_wakeup(panel):
    gate, entered = asyncio.Event(), asyncio.Event()

    async def blocked(raw, addresses):
        entered.set()
        await gate.wait()
    panel.deliver.side_effect = blocked
    draft = await open_draft(panel)
    endpoint = draft["id"] + "/send"
    first = asyncio.create_task(panel.http.post(endpoint, json={"version": 1}))
    await asyncio.wait_for(entered.wait(), 5)
    duplicate = (await panel.http.post(endpoint, json={"version": 1})).json()
    assert duplicate["status"] == "sending"
    gate.set()
    receipt = (await first).json()
    assert receipt["status"] == "sent" and receipt["sent_folder"] == "Sent"
    assert receipt["message_id"].endswith("@example.test>")
    assert (await panel.http.post(endpoint, json={"version": 1})).json() == receipt
    assert app.state.archive_wakeup.is_set()
    panel.deliver.assert_awaited_once()
    panel.copy.assert_awaited_once()
    async with panel.sessions() as db:
        assert await db.scalar(select(ComposeDraft.outgoing)) is None
    assert (await open_draft(panel))["id"] != draft["id"]


@pytest.mark.asyncio
async def test_background_delivery_returns_before_preparation_and_smtp_and_imap(panel, monkeypatch):
    from src.mail.archive_workspace import ArchiveSnapshot, FolderCoverage, WorkspaceArchive

    cache = WorkspaceArchive()
    monkeypatch.setattr(compose, "workspace_archive", cache)
    slow_prepare, slow_smtp, slow_copy = asyncio.Event(), asyncio.Event(), asyncio.Event()
    entered_smtp, entered_copy = asyncio.Event(), asyncio.Event()
    original = compose.service.prepare_outgoing

    async def prepare(*args):
        await slow_prepare.wait()
        return await original(*args)

    async def deliver(*args):
        entered_smtp.set()
        await slow_smtp.wait()

    async def copy(*args, **kwargs):
        entered_copy.set()
        await slow_copy.wait()
        return "Sent"

    monkeypatch.setattr(compose.service, "prepare_outgoing", prepare)
    panel.deliver.side_effect = deliver
    panel.copy.side_effect = copy
    draft = await open_draft(panel)
    path = draft["id"]
    endpoint = path + "/send?background=true"
    snap = ArchiveSnapshot(("test",), (), True, {"Sent": FolderCoverage(7, 1, 0, b"old")},
                           datetime.now(UTC), None)
    cache.snapshot = snap
    generation = cache.generation

    first, duplicate = await asyncio.wait_for(asyncio.gather(*[
        panel.http.post(endpoint, json={"version": 1}) for _ in range(2)
    ]), 2)
    assert 202 in (first.status_code, duplicate.status_code)
    assert first.json()["message_id"] == duplicate.json()["message_id"]
    assert all(r.json()["status"] == "sending" for r in (first, duplicate))
    assert (await panel.http.get(path + "/status")).json()["status"] == "sending"
    slow_prepare.set()
    await asyncio.wait_for(entered_smtp.wait(), 2)
    assert (await panel.http.get(path)).json()["status"] == "sending"
    slow_smtp.set()
    await asyncio.wait_for(entered_copy.wait(), 2)
    latest = (await panel.http.get(path)).json()
    brief = (await panel.http.get(path + "/status")).json()
    assert brief == {key: latest[key] for key in ("id", "status", "error", "version")}
    assert (latest["status"], latest["error"]) == ("copy_pending", "copy_in_progress")
    assert cache.snapshot is snap
    slow_copy.set()
    await asyncio.wait_for(asyncio.gather(*compose.delivery_tasks.values()), 2)
    receipt = (await panel.http.get(path)).json()
    assert receipt["status"] == "sent" and receipt["message_id"] == latest["message_id"]
    assert app.state.archive_wakeup.is_set()
    assert cache.snapshot is snap and snap.coverage["Sent"].digest == b""
    assert not await cache.publish(None, ("test",), generation, (), True, {})
    assert cache.snapshot is snap
    assert (await panel.http.post(endpoint, json={"version": 1})).json() == receipt
    panel.deliver.assert_awaited_once()
    panel.copy.assert_awaited_once()
    sources = {"sources": [{"archive_id": 1}]}
    assert (await panel.http.post("lookup", json=sources)).json()["drafts"] == []
    restored = await panel.http.post("lookup", json={**sources, "receipt_ids": [path]})
    assert restored.json()["drafts"] == [{**receipt, "source_index": 0}]
    unrelated = await panel.http.post("lookup", json={"sources": [{"archive_id": 2}], "receipt_ids": [path]})
    assert unrelated.json()["drafts"] == []


@pytest.mark.asyncio
async def test_background_failure_preserves_draft_and_ambiguous_data_is_never_retried(panel, monkeypatch):
    draft = await open_draft(panel)
    path = draft["id"]
    endpoint = path + "/send?background=true"

    async def send_and_wait(version):
        response = await panel.http.post(endpoint, json={"version": version})
        assert response.status_code == 202
        await asyncio.wait_for(asyncio.gather(*compose.delivery_tasks.values()), 2)
        return (await panel.http.get(path)).json()

    with monkeypatch.context() as broken_original:
        broken_original.setattr(compose.service, "prepare_outgoing", AsyncMock(side_effect=RuntimeError()))
        failed = await send_and_wait(draft["version"])
    assert failed["status"] == "draft" and failed["error"] == "prepare_failed"
    panel.deliver.assert_not_awaited()
    panel.deliver.side_effect = [compose.service.DeliveryRejected(), TimeoutError()]
    failed = await send_and_wait(failed["version"])
    assert failed["status"] == "draft" and failed["error"] == "delivery_rejected"
    uncertain = await send_and_wait(failed["version"])
    assert uncertain["status"] == "unknown" and uncertain["message_id"]
    assert (await panel.http.post(endpoint, json={"version": uncertain["version"]})).json() == uncertain
    assert panel.deliver.await_count == 2 and panel.copy.await_count == 0


@pytest.mark.asyncio
async def test_expired_preparation_restores_editable_draft_without_smtp(panel):
    draft = await open_draft(panel)
    async with panel.sessions() as db:
        row = await db.get(ComposeDraft, draft["id"])
        row.status = "preparing"
        row.message_id = "<never-submitted@example.test>"
        row.updated_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()
    brief = (await panel.http.get(draft["id"] + "/status")).json()
    assert brief["status"] == "draft" and brief["error"] == "prepare_failed"
    got = (await panel.http.get(draft["id"])).json()
    assert got["status"] == "draft" and got["message_id"] is None and got["version"] > draft["version"]
    assert got["body"] == draft["body"] and got["to"] == draft["to"]
    panel.deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_poll_reads_only_receipt_columns(panel):
    draft = await open_draft(panel)
    statements = []
    def observe(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
    engine = panel.sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        response = await panel.http.get(draft["id"] + "/status")
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert response.json() == {key: draft[key] for key in ("id", "version", "status", "error")}
    reads = [statement for statement in statements if "compose_draft" in statement]
    assert len(reads) == 1
    assert not any(field in reads[0] for field in ("body", "subject", "attachment", "outgoing", "compose_draft_files"))


@pytest.mark.asyncio
async def test_delivery_states_preserve_text_and_prevent_resubmission(panel):
    draft = await open_draft(panel)
    endpoint = draft["id"] + "/send"
    panel.deliver.side_effect = compose.service.DeliveryRejected()
    rejected = (await panel.http.post(endpoint, json={"version": 1})).json()
    assert rejected["status"] == "draft" and rejected["error"] == "delivery_rejected"
    panel.deliver.side_effect = TimeoutError()
    unknown = (await panel.http.post(endpoint, json={"version": rejected["version"]})).json()
    assert unknown["status"] == "unknown"
    assert (await panel.http.post(endpoint, json={"version": unknown["version"]})).json() == unknown
    assert panel.deliver.await_count == 2 and panel.copy.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_sent_retry_uses_the_same_accepted_mime_and_never_resends(panel, uncertain):
    draft = await open_draft(panel)
    endpoint = draft["id"]
    panel.copy.side_effect = [compose.service.CopyUnknown() if uncertain else compose.service.CopyPending(), "Sent"]
    pending = (await panel.http.post(endpoint + "/send", json={"version": 1})).json()
    assert pending["status"] == "copy_pending"
    assert (await panel.http.post(endpoint + "/send", json={"version": 1})).json() == pending
    restored = (await panel.http.post(endpoint + "/retry-copy", json={"version": pending["version"]})).json()
    assert restored["status"] == "sent"
    first, second = panel.copy.await_args_list
    assert first.args[2] == second.args[2] == panel.deliver.await_args.args[0]
    assert first.kwargs == {"allow_append": True}
    assert second.kwargs == {"allow_append": not uncertain}
    panel.deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_all_compose_routes_require_owner_cookie_even_on_localhost(panel, monkeypatch):
    draft = await open_draft(panel)
    endpoint = draft["id"]
    requests = [
        ("POST", "open", {"source": {"archive_id": 1}, "mode": "reply"}),
        ("POST", "lookup", {"sources": []}),
        ("GET", endpoint, None),
        ("PUT", endpoint, {"version": 1, "to": [], "subject": "", "body": ""}),
        ("DELETE", endpoint + "?version=1", None),
        ("POST", endpoint + "/send", {"version": 1}),
        ("POST", endpoint + "/retry-copy", {"version": 1}),
        ("POST", endpoint + "/acknowledge-unknown", {"version": 1}),
        ("POST", endpoint + "/release-copy", {"version": 1}),
    ]
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda user, password: True)
    for enabled, auth, code in ((True, None, 401), (True, ("cli", "test"), 403), (False, None, 403)):
        monkeypatch.setattr(settings, "app_auth_enabled", enabled)
        for method, path, body in requests:
            response = await panel.http.request(method, path, json=body, auth=auth)
            assert response.status_code == code, (method, path, response.text)
    panel.deliver.assert_not_awaited()
    panel.copy.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_draft_is_recovered_by_exact_archived_original_after_expunge(panel, monkeypatch, tmp_path):
    root = tmp_path / "mail"
    monkeypatch.setattr(settings, "mail_storage_path", str(root))
    canonical = {"folder": "INBOX", "uid_validity": 11, "uid": 7}
    normalize_source = compose.service.normalize_source

    def normalize(source):
        if source.get("read_binding") == "verified" or source.get("folder") == "INBOX":
            return canonical.copy()
        return normalize_source(source)
    monkeypatch.setattr(compose.service, "normalize_source", normalize)
    first = (await panel.http.post("open", json={"source": {"read_binding": "verified"}, "mode": "reply"})).json()
    digest = "0"*64
    async with panel.sessions() as db:
        email = await db.get(Email, 1)
        email.raw_archive_path = str(root / digest[:2] / (digest + ".eml"))
        await db.commit()
    # A fresh server process or rotated panel secret cannot verify an old
    # browser token. A durable, owner-bound draft still has the raw MIME digest.
    monkeypatch.setattr(settings, "secret_key", "rotated-after-draft-open")
    def fresh_binding_only(source):
        if "archive_id" not in source:
            raise compose.service.ComposeError(409, "Expired preview")
        return normalize_source(source)
    monkeypatch.setattr(compose.service, "normalize_source", fresh_binding_only)
    assert (await open_draft(panel))["id"] == first["id"]
    lookup = (await panel.http.post("lookup", json={"sources": [{"archive_id": 1}]})).json()
    assert lookup["drafts"][0]["id"] == first["id"]
    outgoing = AsyncMock(return_value=(b"mail", ["a@example.test"]))
    monkeypatch.setattr(compose.service, "prepare_outgoing", outgoing)
    result = (await panel.http.post(first["id"] + "/send", json={"version": 1})).json()
    assert result["status"] == "sent" and result["source"] == {"archive_id": 1}
    assert outgoing.await_args.args[1].source == {"archive_id": 1, "sha256": digest}


@pytest.mark.asyncio
@pytest.mark.parametrize("crashed", [False, True])
async def test_manual_unknown_resolution_preserves_old_receipt_and_does_not_send(panel, crashed):
    draft = await open_draft(panel)
    endpoint = draft["id"]
    close = endpoint + "/acknowledge-unknown"
    assert (await panel.http.post(close, json={"version": 1})).status_code == 409
    if crashed:
        async with panel.sessions() as db:
            row = await db.get(ComposeDraft, endpoint)
            row.message_id = "<attempt@example.test>"
            row.status = "sending"
            row.version += 1
            row.updated_at = datetime.now(UTC)
            await db.commit()
            assert (await panel.http.post(close, json={"version": 2})).status_code == 409
            row.updated_at -= timedelta(minutes=5)
            await db.commit()
    else:
        panel.deliver.side_effect = TimeoutError()
        await panel.http.post(endpoint + "/send", json={"version": 1})
    prior = (await panel.http.get(endpoint)).json()
    assert prior["status"] == "unknown"
    assert (await panel.http.post(close, json={"version": prior["version"] - 1})).status_code == 409
    closed = (await panel.http.post(close, json={"version": prior["version"]})).json()
    assert closed["status"] == "unknown_closed" and closed["message_id"] == prior["message_id"]
    assert (await panel.http.post(endpoint + "/send", json={"version": prior["version"]})).json() == closed
    assert (await panel.http.post(close, json={"version": prior["version"]})).json() == closed
    assert (await panel.http.post("lookup", json={"sources": [{"archive_id": 1}]})).json()["drafts"] == []
    assert (await open_draft(panel))["id"] != endpoint
    assert panel.deliver.await_count == int(not crashed)
    panel.copy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_new_draft_preserves_copy_retry_receipt(panel, interrupted):
    first = await open_draft(panel)
    endpoint = first["id"]
    panel.copy.side_effect = [compose.service.CopyPending(), "Sent"]
    pending = (await panel.http.post(endpoint + "/send", json={"version": 1})).json()
    assert pending["status"] == "copy_pending" and not pending["detached"]
    if interrupted:
        async with panel.sessions() as db:
            row = await db.get(ComposeDraft, endpoint)
            row.status = "copying"
            row.updated_at = datetime.now(UTC) - timedelta(minutes=5)
            await db.commit()
    detached = (await panel.http.post(endpoint + "/release-copy", json={"version": pending["version"]})).json()
    assert detached["status"] == "copy_pending" and detached["detached"]
    fresh = await open_draft(panel)
    assert fresh["id"] != endpoint and fresh["status"] == "draft"
    query = {"sources": [{"archive_id": 1}]}
    lookup = (await panel.http.post("lookup", json=query)).json()["drafts"]
    assert {row["id"] for row in lookup} == {endpoint, fresh["id"]}
    copied = (await panel.http.post(endpoint + "/retry-copy", json={"version": detached["version"]})).json()
    assert copied["status"] == "sent"
    assert panel.copy.await_args.kwargs["allow_append"] == (not interrupted)
    remaining = (await panel.http.post("lookup", json=query)).json()["drafts"]
    assert [row["id"] for row in remaining] == [fresh["id"]]
    panel.deliver.assert_awaited_once()
