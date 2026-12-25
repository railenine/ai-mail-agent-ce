"""Archive fast path contracts independent of the production server's capabilities."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aioimaplib
import pytest

from src.mail import archive
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient, _FolderIMAP4, _FolderProtocol, _checkpoint
from test_archive_first_workspace import panel  # noqa: F401


def wire_client(caps, delta=b"", *, enable_ok=True, modseq=b"HIGHESTMODSEQ 3"):
    client = IMAPClient("unit.invalid", 993, "", "")
    protocol = _FolderProtocol(asyncio.get_running_loop(), lambda _: client._connection_lost.set())
    client.client = object.__new__(_FolderIMAP4)
    client.client.timeout = 3
    client.client.protocol = protocol
    protocol.state = aioimaplib.AUTH
    sent = []

    def write(line):
        tag, cmd = line.removesuffix(b"\r\n").split(b" ", 1)
        sent.append(cmd)
        completion = b"OK done"
        if cmd == b"CAPABILITY":
            data = b"* CAPABILITY IMAP4rev1 " + caps + b"\r\n"
        elif cmd == b"ENABLE QRESYNC":
            data = b"* ENABLED QRESYNC\r\n" if enable_ok else b""
            if not enable_ok:
                completion = b"BAD unavailable"
        elif cmd.startswith(b'EXAMINE "INBOX"'):
            data = (b"* 1 EXISTS\r\n* OK [UIDNEXT 3] next\r\n* OK [UIDVALIDITY 1] epoch\r\n"
                    b"* OK [" + modseq + b"] stamp\r\n")
        else:
            assert cmd.startswith(b"UID FETCH")
            data = delta
        asyncio.get_running_loop().call_soon(protocol.data_received, data + tag + b" " + completion + b"\r\n")

    protocol.transport = SimpleNamespace(write=write, abort=Mock(side_effect=lambda: protocol.connection_lost(None)))
    return client, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("special_use", [False, True])
async def test_lost_transport_skips_nested_command_before_timeout_wrapper(special_use):
    client, sent = wire_client(b"MOVE UIDPLUS SPECIAL-USE")
    protocol = client.client.protocol
    protocol.transport.abort()
    assert client._connection_lost.is_set()
    # Cancelling wait_for before its first turn would leak the inner coroutine.
    protocol.execute = AsyncMock()
    protocol.simple_command = AsyncMock()
    with pytest.raises(ConnectionError, match="IMAP connection lost"):
        if special_use:
            await client._list_folder_rows(special_use=True)
        else:
            await client.discover_move_folders()
    protocol.execute.assert_not_called()
    protocol.simple_command.assert_not_called()
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("caps,enable_ok,mode", [
    (b"IDLE", True, None), (b"CONDSTORE", True, "condstore"),
    (b"CONDSTORE QRESYNC ENABLE", False, "condstore"),
    (b"CONDSTORE QRESYNC ENABLE", True, "qresync"),
])
async def test_authenticated_modes_and_earlier_routing(caps, enable_ok, mode):
    vanished = b"VANISHED (EARLIER) 1"
    client, sent = wire_client(caps, b"* " + vanished + b"\r\n", enable_ok=enable_ok)
    await client.enable_archive_changes()
    assert client.archive_resync == mode
    assert await client.examine_folder(MailboxFolder("INBOX", "/", True)) == (1, 1)
    assert sent[-1] == b'EXAMINE "INBOX"' + (b" (CONDSTORE)" if mode == "condstore" else b"")
    if mode is None:
        assert client.archive_checkpoint is None
        return
    assert client.archive_checkpoint == (3, 3)
    if mode == "qresync":
        assert await client.archive_delta(2) == [vanished]
        assert sent[-1].endswith(b"(CHANGEDSINCE 2 VANISHED)")
        assert client.archive_selection_intact
        client.client.protocol.data_received(b"* VANISHED 2\r\n")
        assert not client.archive_selection_intact
    else:
        with pytest.raises(ConnectionError):
            await client.archive_delta(2)
        assert sent[-1].endswith(b"(CHANGEDSINCE 2)")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [b"VANISHED 2", b"2 EXISTS", b"1 EXPUNGE", b"OK [UIDVALIDITY 2] changed"])
async def test_live_mutation_during_delta_is_not_historical(change):
    client, _ = wire_client(b"ENABLE QRESYNC", b"* " + change + b"\r\n")
    await client.enable_archive_changes()
    await client.examine_folder(MailboxFolder("INBOX", "/", True))
    with pytest.raises(ConnectionError):
        await client.archive_delta(2)
    assert not client.client.protocol.expect_earlier


def test_strict_checkpoint_codes():
    data = [b"OK [UIDNEXT 5] next", b"OK [HIGHESTMODSEQ 15] stamp"]
    assert _checkpoint(data, 4) == (5, 15)
    for extra in [b"OK [NOMODSEQ]", data[0], data[1], b"NO [UIDNEXT 17] invalid"]:
        assert _checkpoint([*data, extra], 4) is None
    assert _checkpoint(data, 5) is None
    assert _checkpoint([data[0], b"OK note [HIGHESTMODSEQ 15]"], 4) is None


@pytest.mark.asyncio
async def test_condstore_reconnect_bad_delta_reset_and_periodic_census(panel):
    mail, sync, state, _, _, _ = panel
    select = mail.examine_folder
    mail.archive_resync = "condstore"
    mail.archive_delta = AsyncMock()
    point = (2, 1)

    async def examine(folder):
        result = await select(folder)
        mail.archive_checkpoint = point if folder.path == "INBOX" else None
        return result

    mail.examine_folder = examine
    mail.add("INBOX", 1, "original", 1)
    await sync()
    assert state.snapshot.coverage["INBOX"].unread == 1
    mail.reads.clear()
    await sync()
    assert not [r for r in mail.reads if r[1] == "INBOX"]
    mail.archive_delta.assert_not_awaited()

    header, raw = mail.messages["INBOX"][1]
    mail.messages["INBOX"][1] = replace(header, unread=False), raw
    point = (2, 2)
    mail.archive_delta.return_value = [rb"1 FETCH (MODSEQ (2) FLAGS (\Seen) UID 1)"]
    await sync()
    assert state.snapshot.coverage["INBOX"].unread == 0
    assert not [r for r in mail.reads if r[1] == "INBOX"]
    mail.archive_delta.assert_awaited_once_with(1)

    # Server lost part of the change response. Do not retain, or prune, based on a partial list.
    point = (2, 3)
    mail.messages["INBOX"][1] = header, raw
    mail.archive_delta.return_value = []
    await sync()
    assert ("flags", "INBOX", 1) in mail.reads
    assert ("full", "INBOX", 1) not in mail.reads
    assert state.snapshot.coverage["INBOX"].unread == 1
    mail.reads.clear()
    key = "INBOX", b"", 15
    mail._archive_headers.rounds[key] = 60
    await sync()
    assert ("flags", "INBOX", 1) in mail.reads
    mail.reads.clear()
    mail.epochs["INBOX"] += 1
    await sync()
    assert ("full", "INBOX", 1) in mail.reads
    assert key not in mail._archive_headers.checkpoints
    point = None
    await sync()
    assert ("flags", "INBOX", 1) in mail.reads
    assert not mail._archive_headers.checkpoints


def test_census_with_implicit_modseq():
    from src.mail.imap_client import _flag_rows
    assert _flag_rows([rb"1 FETCH (MODSEQ (2) FLAGS (\Seen) UID 1)"], 1, 1) == {1: (1, False)}
    with pytest.raises(ConnectionError):
        _flag_rows([rb"1 FETCH (MODSEQ (2) FLAGS () UID 1 MODSEQ (3))"], 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("during_enable", [False, True])
async def test_worker_retries_transport_failure_without_extensions(monkeypatch, tmp_path, during_enable):
    @asynccontextmanager
    async def session():
        yield object()

    client = AsyncMock()
    if during_enable:
        client.enable_archive_changes.side_effect = TimeoutError
    scan = AsyncMock(side_effect=[ConnectionError, asyncio.CancelledError])
    monkeypatch.setattr(archive, "AsyncSessionLocal", session)
    monkeypatch.setattr(archive, "sync_imap_archive", scan)
    monkeypatch.setattr(archive, "archive_status", {"state": "ready", "errors": 0})
    monkeypatch.setattr(archive, "_SCAN_INTERVAL", 0)
    with pytest.raises(asyncio.CancelledError):
        await archive.archive_worker(client, tmp_path)
    assert scan.await_count == 2
    assert client.connect.await_count == client.disconnect.await_count == 2 + during_enable
    client.enable_archive_changes.assert_awaited_once()


@pytest.mark.asyncio
async def test_move_during_checkpoint_write_rechecks_before_filing(panel, monkeypatch):
    mail, sync, *_ = panel
    mail.add("INBOX", 1, "original", 1)
    mail.archive_resync = "qresync"
    mail.archive_checkpoint = (2, 1)
    select = mail.examine_folder
    work = archive.run_mail_work
    observations = []
    writes = 0

    async def examine(folder):
        if folder.path == "INBOX":
            observations.append(archive.archive_folder_lock.filing_ready)
        return await select(folder)

    async def overlap(fn, *args, **kwargs):
        nonlocal writes
        if fn is archive.save_checkpoints:
            writes += 1
            if writes == 1:
                async with archive.archive_folder_lock:
                    archive.archive_folder_lock.affect("INBOX", "Filed")
        return await work(fn, *args, **kwargs)

    mail.examine_folder = examine
    monkeypatch.setattr(archive, "run_mail_work", overlap)
    await sync()
    assert writes == 1
    assert observations == [False, False]
    assert archive.archive_folder_lock.filing_ready
