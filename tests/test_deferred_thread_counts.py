"""Opt-in folder counts with isolated HTTP, database and IMAP doubles."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace
from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPReceiptOrderFallback, ReceiptHeaders

LISTING = "/folders/threads"
NOW = datetime(2026, 11, 27, tzinfo=UTC)


@pytest.fixture
def counts_api(monkeypatch):
    root = "<root@example.test>"
    reply = "<reply@example.test>"
    sender = "Sender <sender@example.test>"
    rows = {
        "INBOX": [
            FolderHeader(1, "Topic", sender, NOW, True, root, (root,)),
            FolderHeader(2, "Re: Topic", sender, NOW - timedelta(days=1), False, root, (root,)),
            FolderHeader(3, "(Без темы)", "Unknown", NOW - timedelta(days=2), False, None, ()),
        ],
        "Filed": [FolderHeader(1, "Re: Topic", sender, NOW, False, reply, (root, reply))],
    }
    folders = [MailboxFolder(path, "/", True) for path in rows]
    state = SimpleNamespace(
        rows=rows, commands=[], receipt_fallback=False, block_filed=False,
        received_error=None, connections=0, disconnects=0,
        started=asyncio.Event(), release=asyncio.Event(),
    )

    class Mailbox:
        async def connect(self, *, select_mailbox):
            assert not select_mailbox
            state.connections += 1

        async def disconnect(self):
            state.disconnects += 1

        async def list_folders(self):
            state.commands.append("list")
            return folders

        async def discover_move_folders(self):
            state.commands.append("move_discover")
            return True, folders

        async def examine_folder(self, folder):
            self.path = folder.path
            state.commands.append(("examine", self.path))
            if state.block_filed and self.path == "Filed":
                state.block_filed = False
                state.started.set()
                await state.release.wait()
            return 71, len(rows[self.path])

        async def browse_received_headers(self, total, offset):
            state.commands.append(("received", self.path, offset))
            if state.received_error:
                raise state.received_error
            if state.receipt_fallback:
                raise IMAPReceiptOrderFallback("synthetic receipt-order fallback")
            return ReceiptHeaders(rows[self.path][offset:], rows[self.path])

        async def browse_server_headers(self, total, offset):
            state.commands.append(("server", self.path, offset))
            return rows[self.path][:max(0, total - offset)]

        async def browse_folder_headers(self, total, offset):
            state.commands.append(("count_headers", self.path, offset))
            return rows[self.path]

    monkeypatch.setattr(workspace.settings, "imap_enabled", True)
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", False)
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", False)
    monkeypatch.setattr(workspace.settings, "imap_host", "imap.example.test")
    monkeypatch.setattr(workspace.settings, "imap_user", "first@example.test")
    monkeypatch.setattr(workspace.settings, "secret_key", "synthetic-counts-test-key")
    monkeypatch.setattr(workspace, "IMAPClient", lambda *_: Mailbox())
    state.count = AsyncMock(wraps=workspace.count_live_threads)
    monkeypatch.setattr(workspace, "count_live_threads", state.count)
    db = AsyncMock()
    app = FastAPI()
    app.include_router(workspace.router)
    app.dependency_overrides[workspace.get_db] = lambda: db
    return app, state


async def _get(app, *, path="INBOX", **params):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        return await client.get(LISTING, params={"path": path, **params})


async def test_deferred_returns_while_real_full_count_is_blocked(counts_api):
    app, state = counts_api
    state.block_filed = True
    full_request = asyncio.create_task(_get(app))
    try:
        await asyncio.wait_for(state.started.wait(), timeout=2)
        before = len(state.commands)
        deferred = await asyncio.wait_for(_get(app, counts="deferred"), timeout=2)
        assert not full_request.done()
        assert state.commands[before:] == ["list", ("examine", "INBOX"), ("received", "INBOX", 0)]
        assert state.count.await_count == 1
    finally:
        state.release.set()
        full = await full_request

    assert full.status_code == deferred.status_code == 200
    seed = deferred.json()
    complete = full.json()
    assert seed["counts_deferred"] is True
    assert complete["counts_deferred"] is False
    assert complete["counts_context"] is None
    assert "account_key" not in seed
    assert seed["counts_context"]
    assert [(row["uids"], row["message_count"], row["message_count_partial"]) for row in seed["threads"]] == [
        ([1, 2], 1, True), ([3], 1, False),
    ]  # Duplicate Message-ID is one verified member; the unthreadable row is exact.
    assert [(row["message_count"], row["message_count_partial"]) for row in complete["threads"]] == [
        (2, False), (1, False),
    ]
    assert seed["threads"][0]["subject"] == "Topic"
    assert all("agent" not in thread for thread in seed["threads"])
    assert seed["threads"][0]["unread"] is True
    for page in (seed, complete):
        del page["counts_deferred"], page["counts_context"]
        for row in page["threads"]:
            del row["message_count"], row["message_count_partial"]
    assert seed == complete


async def test_optional_refinements_fail_fast_without_blocking_navigation_or_foreground(counts_api):
    app, state = counts_api
    state.block_filed = True
    running = asyncio.create_task(_get(app, counts="full"))
    try:
        await asyncio.wait_for(state.started.wait(), timeout=2)
        assert state.connections == 1
        rejected = await asyncio.wait_for(asyncio.gather(*(
            _get(app, path="Filed", counts="full") for _ in range(3)
        )), timeout=2)
        assert all(response.status_code == 503 and response.json() == {"detail": {"code": "counts_busy"}}
                   for response in rejected)
        assert state.connections == 1 and state.count.await_count == 1

        # A different folder can still load its seed page. Omitting the counts
        # parameter also retains the normal behavior, even during refinement.
        navigation, foreground = await asyncio.wait_for(asyncio.gather(
            _get(app, path="Filed", counts="deferred"),
            _get(app, offset=2),
        ), timeout=2)
        assert not running.done()
        assert state.connections == 3 and state.count.await_count == 2
        assert navigation.status_code == 200 and navigation.json()["counts_deferred"] is True
        assert foreground.status_code == 200 and foreground.json()["counts_context"] is None
        assert foreground.json()["threads"][0]["message_count"] == 1
    finally:
        state.release.set()
        full = await running

    assert full.status_code == 200
    assert (await _get(app, path="Filed", counts="full")).status_code == 200


async def test_optional_refinement_releases_slot_on_cancellation(counts_api):
    app, state = counts_api
    state.block_filed = True
    running = asyncio.create_task(_get(app, counts="full"))
    try:
        await asyncio.wait_for(state.started.wait(), timeout=2)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    assert state.disconnects == 1
    assert (await _get(app, counts="full")).status_code == 200


async def test_optional_refinement_releases_slot_on_imap_error(counts_api):
    app, state = counts_api
    state.received_error = ConnectionError("synthetic IMAP failure")
    response = await _get(app, counts="full")
    assert response.status_code == 503
    assert response.json() == {"detail": "IMAP folder data is unavailable"}
    assert state.disconnects == 1

    state.received_error = None
    assert (await _get(app, counts="full")).status_code == 200


async def test_explicit_full_scope_matches_and_changes_across_account_or_folder(counts_api, monkeypatch):
    app, state = counts_api
    seed = (await _get(app, counts="deferred")).json()
    full = (await _get(app, counts="full")).json()
    other_folder = (await _get(app, path="Filed", counts="deferred")).json()
    monkeypatch.setattr(workspace.settings, "imap_user", "second@example.test")
    other_account = (await _get(app, counts="full")).json()
    assert full["counts_deferred"] is False
    assert full["counts_context"] == seed["counts_context"]
    assert len({seed["counts_context"], other_account["counts_context"], other_folder["counts_context"]}) == 3
    assert full["threads"][0]["message_count"] == 2
    assert "account_key" not in full
    assert state.count.await_count == 2


async def test_deferred_with_only_exact_rows_has_no_refinement_and_keeps_move_binding(counts_api, monkeypatch):
    app, state = counts_api
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", True)
    state.rows["INBOX"] = state.rows["INBOX"][-1:]
    state.receipt_fallback = True
    response = await _get(app, counts="deferred")
    assert response.status_code == 200
    page = response.json()
    assert page["order_mode"] == "server"
    assert page["total"] == page["scanned"] == 1 and page["has_more"] is False
    assert page["threads"][0]["message_count"] == 1
    assert page["threads"][0]["message_count_partial"] is False
    assert page["counts_deferred"] is False
    assert page["counts_context"] and page["counts_context"] != page["account_key"]
    assert state.commands == [
        "move_discover", ("examine", "INBOX"), ("received", "INBOX", 0), ("server", "INBOX", 0),
    ]
    state.count.assert_not_called()


async def test_archive_search_keeps_exact_counts_without_imap_or_extra_archive_reads(counts_api, monkeypatch):
    app, state = counts_api
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", True)
    first = SimpleNamespace(
        id=1, uid=5, folder="INBOX", subject="Topic", sender="First", received_at=NOW, is_read=False,
    )
    reply = SimpleNamespace(id=2, folder="Filed", subject="Specific different reply", sender="Second", is_read=True)
    unrelated = SimpleNamespace(uid=1, folder="INBOX", subject="Unrelated", sender="Other", is_read=True)
    archive = AsyncMock(return_value=(42, [(first, [first, reply]), (unrelated, [unrelated])]))
    monkeypatch.setattr(workspace, "archived_groups", archive)
    response = await _get(app, counts="deferred", q="specific")
    assert response.status_code == 200
    page = response.json()
    assert page["archived"] is True and page["uid_validity"] == 42
    assert page["counts_deferred"] is False and page["counts_context"] is None
    assert [(row["uids"], row["message_count"], row["message_count_partial"]) for row in page["threads"]] == [
        ([5], 2, False),
    ]
    assert not state.commands
    state.count.assert_not_called()
    archive.assert_awaited_once()


async def test_invalid_count_mode_does_not_open_imap(counts_api):
    app, state = counts_api
    assert (await _get(app, counts="invalid")).status_code == 422
    assert not state.commands
