import asyncio
import os
import stat
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr

from src.api import workspace, workspace_move
from src.config import settings
from src.db import get_db
from src.mail.folder_browse import FolderHeader
from src.mail.folders import parse_folders
from src.mail.imap_move import IMAPMoveError
from src.main import app


BASE = "/api/workspace/folders"
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def panel(monkeypatch, tmp_path):
    for key, value in {
        "imap_enabled": True, "imap_move_enabled": True, "mail_sync_on_start": False,
        "app_auth_enabled": False, "imap_user": "test@example.test", "secret_key": "synthetic",
        "mail_storage_path": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, key, value)
    db = AsyncMock()
    db.scalar.return_value = None  # No archive-only folders reserve these synthetic mailbox names.
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    folders = parse_folders([b'() "/" INBOX', b'(\\Sent) "/" Posted', b'() "/" Filed'])
    imap = AsyncMock()
    imap.list_folders.return_value = folders
    imap.discover_move_folders.return_value = True, folders
    imap.examine_folder.return_value = 11, 1
    imap.browse_folder_headers.return_value = [FolderHeader(1, "test", "sender", None, False, "", ())]
    imap.browse_received_headers.return_value = imap.browse_folder_headers.return_value

    @asynccontextmanager
    async def session():
        yield imap

    monkeypatch.setattr(workspace, "imap_session", session)
    monkeypatch.setattr(workspace_move, "store", workspace_move.PreviewStore())
    data = {"destination_uidvalidity": 32, "complete": False, "rows": [
        {"folder": folder, "uid": i, "uid_validity": 11, "subject": str(i), "sender": "sender", "date": None,
         "state": state}
        for i, (folder, state) in enumerate([
            ("INBOX", "eligible"), ("Posted", "sent_opt_in"), ("Projects", "eligible"),
            ("Filed", "already_at_destination"), ("Trash", "protected"),
        ], 1)
    ]}
    preview = AsyncMock(return_value=data)
    check = AsyncMock()
    monkeypatch.setattr(workspace.thread_move, "preview_thread_move", preview)
    monkeypatch.setattr(workspace.thread_move, "preflight_thread_move", check)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost", headers={"Sec-Fetch-Site": "same-origin"},
    ) as client:
        yield client, imap, preview, check


async def issue(panel):
    client, imap, preview, _ = panel
    listing = (await client.get(f"{BASE}/threads", params={"path": "INBOX", "live_only": True})).json()
    anchor = {"folder": "INBOX", "uid": listing["threads"][0]["uids"][0], "uid_validity": listing["uid_validity"],
              "account_key": listing["account_key"]}
    response = await client.post(f"{BASE}/move/preview", json={"anchor": anchor, "destination_folder": "Filed"})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    preview.assert_awaited_with(imap, anchor_folder="INBOX", anchor_uidvalidity=11, anchor_uid=1,
                                destination_folder="Filed")
    data = response.json()
    assert data["complete"] is False
    assert set(data) == {"preview_id", "expires_at", "destination_folder", "complete", "rows"}
    assert all(set(row) == {"row_id", "folder", "subject", "sender", "date", "state"} for row in data["rows"])
    return data["preview_id"], [row["row_id"] for row in data["rows"]]


async def confirm(panel, key, selected, **kwargs):
    return await panel[0].post(f"{BASE}/move/confirm", json={
        "preview_id": key, "selected_row_ids": selected, **kwargs,
    })


@pytest.mark.parametrize("invalid", ["sent", "destination", "protected", "foreign", "duplicate", "limit"])
async def test_invalid_subset_never_starts_preflight(panel, invalid):
    key, ids = await issue(panel)
    selected = {
        "sent": [ids[0], ids[1]], "destination": [ids[0], ids[3]], "protected": [ids[0], ids[4]],
        "foreign": [ids[0], "Z" * 32], "duplicate": [ids[0], ids[0]], "limit": [ids[0]] * 51,
    }[invalid]
    assert (await confirm(panel, key, selected, include_sent=invalid != "sent")).status_code == 422
    panel[3].assert_not_awaited()
    panel[1].move_message.assert_not_awaited()


@pytest.mark.parametrize("failure,status", [("move_uncertain", "unknown"), ("stale_source", "not_moved")])
async def test_partial_results_stop_and_replay_is_rejected(panel, failure, status):
    _, imap, preview, check = panel
    key, ids = await issue(panel)
    imap.move_message.side_effect = [None, IMAPMoveError(failure)]
    response = await confirm(panel, key, ids[:3], include_sent=True)
    assert response.status_code == 200
    assert response.json() == {"results": [
        {"row_id": row_id, "status": value} for row_id, value in zip(ids, ("moved", status, "not_attempted"))
    ]}
    check.assert_awaited_once_with(imap, rows=preview.return_value["rows"][:3], destination_folder="Filed",
                                   destination_uidvalidity=32)
    first, second = [call.kwargs for call in imap.move_message.await_args_list]
    assert not first["include_sent"] and second == {
        "source_folder": "Posted", "source_uidvalidity": 11, "uid": 2, "destination_folder": "Filed",
        "expected_destination_uidvalidity": 32, "include_sent": True,
    }
    assert (await confirm(panel, key, ids[:1])).status_code == 409
    assert imap.move_message.await_count == 2


@pytest.mark.parametrize("reason", ["expired", "account", "preflight"])
async def test_stale_confirmation_never_moves(panel, monkeypatch, reason):
    key, ids = await issue(panel)
    if reason == "expired":
        workspace_move.store.plans[key].deadline = 0
    elif reason == "account":
        monkeypatch.setattr(settings, "imap_user", "other@example.test")
    else:
        panel[3].side_effect = IMAPMoveError("stale_source")
    assert (await confirm(panel, key, ids[:1])).status_code == 409
    assert (await confirm(panel, key, ids[:1])).status_code == 409
    panel[1].move_message.assert_not_awaited()


async def test_store_capacity_reclaims_expired_plans(panel, monkeypatch):
    monkeypatch.setattr(workspace_move, "MAX_PLANS", 1)
    key, _ = await issue(panel)
    payload = {
        "anchor": {"folder": "INBOX", "uid_validity": 11, "uid": 1, "account_key": workspace._move_account_key()},
        "destination_folder": "Filed",
    }
    response = await panel[0].post(f"{BASE}/move/preview", json=payload)
    assert response.status_code == 429
    assert panel[2].await_count == 1
    workspace_move.store.plans[key].deadline = 0
    new_key, _ = await issue(panel)
    assert list(workspace_move.store.plans) == [new_key]
    panel[1].move_message.assert_not_awaited()


async def test_concurrent_confirmation_consumes_plan_before_preflight(panel):
    key, ids = await issue(panel)
    other, other_ids = await issue(panel)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_check(*args, **kwargs):
        started.set()
        await release.wait()

    panel[3].side_effect = delayed_check
    first = asyncio.create_task(confirm(panel, key, ids[:1]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        busy = await confirm(panel, other, other_ids[:1])
        assert busy.status_code == 409 and busy.json()["detail"]["code"] == "move_busy"
        preview_busy = await panel[0].post(f"{BASE}/move/preview", json={
            "anchor": {"folder": "INBOX", "uid": 1, "uid_validity": 11, "account_key": workspace._move_account_key()},
            "destination_folder": "Filed",
        })
        assert preview_busy.status_code == 409 and preview_busy.json()["detail"]["code"] == "move_busy"
        assert panel[2].await_count == 2
        panel[1].move_message.assert_not_awaited()
    finally:
        release.set()
    assert (await first).json() == {"results": [{"row_id": ids[0], "status": "moved"}]}
    assert (await confirm(panel, other, other_ids[:1])).json()["detail"]["code"] == "preview_expired"
    panel[1].move_message.assert_awaited_once()


async def test_unknown_outcome_protects_uid_pair_even_after_restart_and_key_rotation(panel, monkeypatch):
    key, ids = await issue(panel)
    panel[1].move_message.side_effect = IMAPMoveError("move_uncertain")
    response = await confirm(panel, key, ids[:1])
    assert response.json()["results"][0]["status"] == "unknown"
    monkeypatch.setattr(workspace_move, "store", workspace_move.PreviewStore())
    monkeypatch.setattr(settings, "secret_key", "synthetic-rotated-secret")
    key, ids = await issue(panel)
    assert (await confirm(panel, key, ids[:1])).status_code == 422
    panel[1].move_message.assert_awaited_once()
    panel[1].move_message.side_effect = None
    key, ids = await issue(panel)
    assert (await confirm(panel, key, [ids[2]])).json()["results"][0]["status"] == "moved"


async def test_unknown_source_renamed_or_colliding_in_another_folder_never_retried(panel, monkeypatch):
    client, imap, preview, check = panel
    key, ids = await issue(panel)
    source = preview.return_value["rows"][2]
    preview.return_value["rows"] = [dict(source, folder="Unrelated")]
    older_key, older_ids = await issue(panel)
    imap.move_message.side_effect = IMAPMoveError("move_uncertain")
    assert (await confirm(panel, key, [ids[2]])).json()["results"][0]["status"] == "unknown"
    older_confirm = await confirm(panel, older_key, older_ids)
    assert older_confirm.status_code == 409 and older_confirm.json()["detail"]["code"] == "reconciliation_required"
    preview.return_value["rows"] = [dict(source, folder=name) for name in ("Renamed", "Unrelated")]
    payload = {"anchor": {"folder": "Renamed", "uid": source["uid"], "uid_validity": source["uid_validity"],
                          "account_key": workspace._move_account_key()}, "destination_folder": "Filed"}
    for index in (0, 1):
        response = await client.post(f"{BASE}/move/preview", json=payload)
        assert response.status_code == 200
        data = response.json()
        assert [r["state"] for r in data["rows"]] == ["protected", "protected"]
        rejected = await confirm(panel, data["preview_id"], [data["rows"][index]["row_id"]])
        assert rejected.status_code == 422
    check.assert_awaited_once()
    imap.move_message.assert_awaited_once()
    monkeypatch.setattr(settings, "imap_user", "independent@example.test")
    key, ids = await issue(panel)
    imap.move_message.side_effect = None
    assert (await confirm(panel, key, ids[:1])).json()["results"][0]["status"] == "moved"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
async def test_private_move_store_modes_and_restrictive_owner_permissions(panel, tmp_path):
    await issue(panel)
    root = tmp_path / ".move-control"
    dbs = [root / name for name in ("admission.sqlite3", "journal.sqlite3")]
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in dbs)
    root.chmod(0o755)
    dbs[0].chmod(0o644)
    await issue(panel)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(dbs[0].stat().st_mode) == 0o600
    dbs[1].chmod(0o400)
    response = await panel[0].post(f"{BASE}/move/preview", json={
        "anchor": {"folder": "INBOX", "uid": 1, "uid_validity": 11, "account_key": workspace._move_account_key()},
        "destination_folder": "Filed",
    })
    assert response.status_code == 503 and response.json()["detail"]["code"] == "move_store_unavailable"
    assert stat.S_IMODE(dbs[1].stat().st_mode) == 0o400
    assert panel[2].await_count == 2


async def test_execution_budget_stops_in_flight_move_and_never_starts_next(panel, monkeypatch):
    key, ids = await issue(panel)
    # Expire the real timeout during MOVE, regardless of how long SQLite took
    # to reserve the first message before the request started.
    budget = None

    def capture_timeout(deadline):
        nonlocal budget
        budget = asyncio.timeout_at(deadline)
        return budget

    monkeypatch.setattr(workspace_move, "asyncio", Mock(wraps=asyncio, timeout_at=capture_timeout))

    async def slow_move(**kwargs):
        budget.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    panel[1].move_message.side_effect = slow_move
    result = await asyncio.wait_for(confirm(panel, key, [ids[0], ids[2]]), timeout=5)
    assert budget is not None and budget.expired()
    assert [r["status"] for r in result.json()["results"]] == ["unknown", "not_attempted"]
    panel[1].move_message.assert_awaited_once()


async def test_full_uncertainty_journal_refuses_even_disjoint_confirm_before_imap(panel, monkeypatch):
    monkeypatch.setattr(workspace_move, "MAX_UNRESOLVED", 1)
    key, ids = await issue(panel)
    panel[1].move_message.side_effect = IMAPMoveError("move_uncertain")
    assert (await confirm(panel, key, ids[:1])).json()["results"][0]["status"] == "unknown"
    key, ids = await issue(panel)
    rejected = await confirm(panel, key, [ids[2]])
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "reconciliation_required"
    panel[3].assert_awaited_once()
    panel[1].move_message.assert_awaited_once()


async def test_list_omits_key_without_move_capabilities_and_legacy_sent_has_no_source(panel, monkeypatch):
    client, imap, _, _ = panel
    imap.discover_move_folders.return_value = False, imap.list_folders.return_value
    listing = await client.get(f"{BASE}/threads", params={"path": "INBOX"})
    assert listing.status_code == 200 and "account_key" not in listing.json()
    message = {"folder": "Posted", "uid": 1, "sender": "test", "received_at": None, "sent_at": None,
               "body_text": "", "formatted": None, "attachments": [], "truncated": False, "unread": False}
    monkeypatch.setattr(workspace, "load_thread", AsyncMock(return_value=([message], False)))
    detail = await client.get(f"{BASE}/messages", params={
        "path": "Posted", "uid_validity": 11, "uids": "1", "live_only": True,
    })
    assert detail.status_code == 200 and detail.json()["messages"][0].get("move_source") is None


async def test_panel_security_and_move_gates_cover_both_checklist_routes(panel, monkeypatch):
    client, imap, preview, check = panel
    key, ids = await issue(panel)
    preview.reset_mock()
    payloads = {
        "preview": {"anchor": {"folder": "INBOX", "uid_validity": 11, "uid": 1,
                               "account_key": workspace._move_account_key()}, "destination_folder": "Filed"},
        "confirm": {"preview_id": key, "selected_row_ids": ids[:1]},
    }
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "test")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("synthetic-password"))
    auth = ("test", "synthetic-password")
    for name, payload in payloads.items():
        url = f"{BASE}/move/{name}"
        assert (await client.post(url, json=payload)).status_code == 401
        cross_site = await client.post(url, json=payload, auth=auth, headers={"Sec-Fetch-Site": "cross-site"})
        assert cross_site.status_code == 403
        for setting in ("imap_enabled", "imap_move_enabled"):
            with monkeypatch.context() as disabled:
                disabled.setattr(settings, setting, False)
                assert (await client.post(url, json=payload, auth=auth)).json()["detail"]["code"] == "move_disabled"
    payloads["preview"]["anchor"]["account_key"] = "f" * 64
    response = await client.post(f"{BASE}/move/preview", json=payloads["preview"], auth=auth)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "account_changed"
    preview.assert_not_awaited()
    check.assert_not_awaited()
    imap.move_message.assert_not_awaited()
