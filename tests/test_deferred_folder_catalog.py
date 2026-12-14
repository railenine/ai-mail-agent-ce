"""Catalog opt-ins using HTTP and the real IMAP client against a synthetic server."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace
from src.mail.imap_client import IMAPClient


@pytest.fixture
async def catalog_api(monkeypatch):
    state = SimpleNamespace(
        folders=[
            br'() "/" "INBOX"',
            br'(\Sent) "/" "Sent"',
            br'(\Noselect) "/" "Work"',
            br'() "/" "Work/Design"',
            br'() "/" "Work/Failed"',
        ],
        commands=[], block_status=False, drop_status=False, move_supported=True,
        started=asyncio.Event(), release=asyncio.Event(),
    )
    connections = set()

    async def serve_imap(reader, writer):
        history = []
        state.commands.append(history)
        try:
            writer.write(b"* OK Synthetic IMAP4rev1 ready\r\n")
            await writer.drain()
            while line := await reader.readline():
                tag, request = line.rstrip(b"\r\n").split(b" ", 1)
                verb = request.split(b" ", 1)[0]
                history.append(verb)
                result = b"OK Done"
                if verb == b"CAPABILITY":
                    capabilities = b"IMAP4rev1 MOVE UIDPLUS" if state.move_supported else b"IMAP4rev1"
                    writer.write(b"* CAPABILITY " + capabilities + b"\r\n")
                elif verb == b"LOGIN":
                    pass
                elif verb == b"LIST":
                    for row in state.folders:
                        writer.write(b"* LIST " + row + b"\r\n")
                elif verb == b"STATUS":
                    path, fields = request.removeprefix(b"STATUS ").split(b" ", 1)
                    assert fields == b"(UNSEEN)"
                    assert path != b'"Work"'
                    if state.block_status:
                        state.block_status = False
                        state.started.set()
                        await state.release.wait()
                    if state.drop_status:
                        state.drop_status = False
                        break
                    if path == b'"Work/Failed"':
                        result = b"NO Status unavailable"
                    elif path == b'"Work/Design"':
                        writer.write(b"* STATUS " + path + b" (MESSAGES 10)\r\n")
                    else:
                        count = b"7" if path == b'"INBOX"' else b"0"
                        writer.write(b"* STATUS " + path + b" (UNSEEN " + count + b")\r\n")
                elif verb == b"LOGOUT":
                    writer.write(b"* BYE Logging out\r\n")
                else:
                    raise AssertionError(f"Unexpected command: {verb!r}")
                writer.write(tag + b" " + result + b"\r\n")
                await writer.drain()
                if verb == b"LOGOUT":
                    break
        finally:
            writer.close()
            await writer.wait_closed()

    def on_client(reader, writer):
        connections.add(asyncio.create_task(serve_imap(reader, writer)))

    server = await asyncio.start_server(on_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(workspace.settings, "imap_enabled", True)
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", True)
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", False)
    monkeypatch.setattr(workspace.settings, "imap_host", "imap.example.test")
    monkeypatch.setattr(workspace.settings, "imap_user", "first@example.test")
    monkeypatch.setattr(workspace.settings, "secret_key", "synthetic-catalog-test-key")
    monkeypatch.setattr(workspace, "IMAPClient", lambda *_: IMAPClient(
        "127.0.0.1", port, "synthetic", "synthetic", use_ssl=False,
    ))
    db = AsyncMock()
    db.scalar.return_value = 12
    app = FastAPI()
    app.include_router(workspace.router)
    app.dependency_overrides[workspace.get_db] = lambda: db
    async with server, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        try:
            yield client, state, db
        finally:
            state.release.set()
            await asyncio.wait_for(asyncio.gather(*connections), timeout=5)


def _counts(payload):
    return {row["path"]: row["unread_count"] for row in payload["folders"]}


def _structure(payload):
    return [{key: value for key, value in row.items() if key not in {"unread_count", "imap_unread_count"}}
            for row in payload["folders"]]


async def test_deferred_catalog_preserves_structure_move_and_archive_without_status(catalog_api, monkeypatch):
    client, state, db = catalog_api
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", True)
    response = await client.get("/folders", params={"unread": "deferred"})
    assert response.status_code == 200
    seed = response.json()
    assert seed["enabled"] and seed["move_enabled"] and seed["unread_deferred"]
    assert seed["catalog_context"] and seed["catalog_context"] != workspace._move_account_key()
    assert seed["archive"]["messages_archived"] == 12
    db.scalar.assert_awaited_once()
    assert state.commands == [[b"CAPABILITY", b"LOGIN", b"CAPABILITY", b"LIST", b"LOGOUT"]]
    assert [row["path"] for row in seed["folders"] if row["move_target"]] == ["INBOX", "Work/Design", "Work/Failed"]
    assert _counts(seed) == dict.fromkeys(["INBOX", "Sent", "Work", "Work/Design", "Work/Failed"])

    full = (await client.get("/folders", params={"unread": "full"})).json()
    assert full["enabled"] and full["move_enabled"] and not full["unread_deferred"]
    assert full["catalog_context"] == seed["catalog_context"]
    assert _structure(seed) == _structure(full)
    assert state.commands[1].count(b"STATUS") == 4
    assert _counts(full) == {"INBOX": 7, "Sent": 0, "Work": None, "Work/Design": None, "Work/Failed": None}

    legacy = (await client.get("/folders")).json()
    assert _structure(legacy) == _structure(full)
    assert set(legacy) == {"enabled", "move_enabled", "folders", "archive"}
    assert state.commands[2].count(b"STATUS") == 4
    assert _counts(legacy) == {"INBOX": 7, "Sent": 0, "Work": 0, "Work/Design": 0, "Work/Failed": 0}


async def test_full_catalog_admission_is_non_queuing_and_does_not_block_foreground(catalog_api):
    client, state, _ = catalog_api
    state.block_status = True
    running = asyncio.create_task(client.get("/folders", params={"unread": "full"}))
    try:
        await asyncio.wait_for(state.started.wait(), timeout=3)
        busy = await asyncio.wait_for(asyncio.gather(*(
            client.get("/folders", params={"unread": "full"}) for _ in range(3)
        )), timeout=3)
        assert all(response.status_code == 503 and response.json() == {"detail": {"code": "unread_busy"}}
                   for response in busy)
        assert len(state.commands) == 1

        seed, legacy = await asyncio.wait_for(asyncio.gather(
            client.get("/folders", params={"unread": "deferred"}), client.get("/folders"),
        ), timeout=3)
        assert seed.status_code == legacy.status_code == 200
        assert sorted(history.count(b"STATUS") for history in state.commands[1:]) == [0, 4]
        assert not running.done()
    finally:
        state.release.set()
        full = await asyncio.wait_for(running, timeout=5)

    assert full.status_code == 200
    assert (await client.get("/folders", params={"unread": "full"})).status_code == 200


async def test_full_catalog_releases_slot_after_transport_failure_and_cancellation(catalog_api):
    client, state, _ = catalog_api
    state.drop_status = True
    failed = await asyncio.wait_for(client.get("/folders", params={"unread": "full"}), timeout=5)
    assert failed.status_code == 503
    assert failed.json() == {"detail": "IMAP folder data is unavailable"}

    state.block_status = True
    running = asyncio.create_task(client.get("/folders", params={"unread": "full"}))
    try:
        await asyncio.wait_for(state.started.wait(), timeout=3)
    finally:
        running.cancel()
        state.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=5)

    assert (await client.get("/folders", params={"unread": "full"})).status_code == 200


async def test_catalog_context_is_bound_to_account_structure_and_move_eligibility(catalog_api, monkeypatch):
    client, state, _ = catalog_api

    async def context():
        return (await client.get("/folders", params={"unread": "deferred"})).json()["catalog_context"]

    first = await context()
    monkeypatch.setattr(workspace.settings, "imap_user", "second@example.test")
    other_account = await context()
    state.folders.append(br'() "/" "New"')
    other_structure = await context()
    state.move_supported = False
    without_move = await context()
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", False)
    assert await context() == without_move  # Same exposed catalog, plain LIST.
    assert len({first, other_account, other_structure, without_move}) == 4
    assert all(b"STATUS" not in commands for commands in state.commands)


async def test_reader_account_context_ignores_folder_structure_move_and_password(catalog_api, monkeypatch):
    client, state, _ = catalog_api

    async def catalog(mode):
        response = await client.get("/folders", params={"unread": mode})
        assert response.status_code == 200
        return response.json()

    initial = await catalog("deferred")
    context = initial["reader_account_context"]
    assert re.fullmatch(r"[0-9a-f]{64}", context)
    assert context not in (initial["catalog_context"], workspace._move_account_key(), workspace.reader_key().hex())
    state.folders.append(br'() "/" "New"')
    state.move_supported = False
    monkeypatch.setattr(workspace.settings, "imap_password", "changed-synthetic-password")
    changed = await catalog("full")
    assert changed["catalog_context"] != initial["catalog_context"]
    assert changed["reader_account_context"] == context
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", False)
    assert (await catalog("deferred"))["reader_account_context"] == context

    monkeypatch.setattr(workspace.settings, "imap_user", "different@example.test")
    assert (await catalog("deferred"))["reader_account_context"] != context


async def test_disabled_or_empty_catalog_does_not_request_enrichment(catalog_api, monkeypatch):
    client, state, _ = catalog_api
    state.folders[:] = [br'(\Noselect) "/" "Work"']
    deferred = (await client.get("/folders", params={"unread": "deferred"})).json()
    assert deferred["catalog_context"] and not deferred["unread_deferred"]
    assert _counts(deferred) == {"Work": None}
    assert b"STATUS" not in state.commands[0]

    monkeypatch.setattr(workspace.settings, "imap_enabled", False)
    disabled = {"enabled": False, "move_enabled": False, "folders": []}
    for mode in ("deferred", "full"):
        assert (await client.get("/folders", params={"unread": mode})).json() == {
            **disabled, "unread_deferred": False, "catalog_context": None, "reader_account_context": None,
        }
    assert (await client.get("/folders")).json() == disabled
    assert (await client.get("/folders", params={"unread": "invalid"})).status_code == 422
    assert len(state.commands) == 1
