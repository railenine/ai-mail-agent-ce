"""Read-only archive scans over the real aioimaplib protocol and a synthetic transport."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import Mock

import aioimaplib
import pytest

from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient, IMAPReceiptOrderUnavailable, _FolderIMAP4, _FolderProtocol

pytestmark = pytest.mark.asyncio
_FOLDER = MailboxFolder("INBOX", "/", True)
_ONE = b"* 1 FETCH (UID 11 FLAGS (\\Seen))\r\n"
_TWO = b"* 2 FETCH (FLAGS () UID 25)\r\n"


async def examined(total, respond, *, sticky=True):
    session = IMAPClient("unused.invalid", 993, "synthetic", "synthetic")
    protocol = _FolderProtocol(asyncio.get_running_loop(), lambda _: session._connection_lost.set())
    session.client = object.__new__(_FolderIMAP4)
    session.client.timeout = 5
    session.client.protocol = protocol
    protocol.state = aioimaplib.AUTH
    sent = []

    def write(line):
        tag, cmd = line.removesuffix(b"\r\n").split(b" ", 1)
        if cmd == b'EXAMINE "INBOX"':
            payload = f"* {total} EXISTS\r\n* OK [UIDVALIDITY 9] fixed\r\n".encode()
            if not sticky:
                payload += b"* OK [UIDNOTSTICKY] volatile\r\n"
            status = b"OK [READ-ONLY] done"
        else:
            sent.append(cmd)
            payload, status = respond(cmd)
        data = payload + tag + b" " + status + b"\r\n"
        asyncio.get_running_loop().call_soon(protocol.data_received, data)

    protocol.transport = SimpleNamespace(write=write, abort=Mock(side_effect=lambda: protocol.connection_lost(None)))
    assert await session.examine_folder(_FOLDER) == (9, total)
    return session, sent


async def test_archive_flags_exact_seen_and_uid_order():
    rows = (_TWO + _ONE + b"* 4 FETCH (FLAGS ($tag \\Answered \\SEEN) UID 4294967295)\r\n"
            b"* 3 FETCH (UID 37 FLAGS (\\Recent \\SeenOther \\Flagged))\r\n")
    session, sent = await examined(4, lambda _: (rows, b"OK done"))
    assert await session.archive_uid_flags(4) == {11: False, 25: True, 37: True, 4294967295: False}
    assert sent == [b"FETCH 1:4 (UID FLAGS)"]
    assert session.archive_selection_intact


async def test_empty_archive_does_not_fetch():
    session, sent = await examined(0, None)
    assert await session.archive_uid_flags(0) == {}
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(1)
    assert not sent


@pytest.mark.parametrize("uid", [500, 498, 900])
async def test_batch_boundaries(uid):
    def respond(command):
        start, stop = map(int, re.fullmatch(rb"FETCH (\d+):(\d+) \(UID FLAGS\)", command).groups())
        data = b"".join(f"* {i} FETCH (UID {uid if i == 501 else i} FLAGS ())\r\n".encode()
                        for i in range(start, stop + 1))
        return data, b"OK done"

    session, sent = await examined(501, respond)
    if uid > 500:
        assert await session.archive_uid_flags(501) == {v: True for v in [*range(1, 501), uid]}
    else:
        with pytest.raises(IMAPReceiptOrderUnavailable):
            await session.archive_uid_flags(501)
    assert sent == [b"FETCH 1:500 (UID FLAGS)", b"FETCH 501:501 (UID FLAGS)"]


@pytest.mark.parametrize("second", [
    b"", _ONE, _TWO + _TWO, _TWO.replace(b"2 FETCH", b"3 FETCH"),
    _TWO.replace(b"UID 25", b"UID 11"), _TWO.replace(b"UID 25", b"UID 10"),
    _TWO.replace(b"UID 25", b"UID 0"), _TWO.replace(b"UID 25", b"UID 4294967296"),
    _TWO.replace(b"UID 25", b"UID 025"), _TWO.replace(b" UID 25", b""),
    _TWO.replace(b"FLAGS", b"UID 21 FLAGS"), _TWO.replace(b"FLAGS () ", b""),
    _TWO.replace(b"FLAGS ()", b"FLAGS () FLAGS (\\Seen)"),
    _TWO.replace(b"FLAGS ()", b'FLAGS ("bad flag")'),
])
async def test_partial_or_ambiguous_never_returns_a_subset(second):
    session, _ = await examined(2, lambda _: (_ONE + second, b"OK done"))
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(2)


@pytest.mark.parametrize("status", [b"NO denied", b"BAD command", b"OK [UIDVALIDITY 10] changed"])
async def test_failed_or_changed_completion(status):
    session, _ = await examined(1, lambda _: (_ONE, status))
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(1)


@pytest.mark.parametrize("update", [
    b"1 EXPUNGE", b"2 EXISTS", b"VANISHED 11", b"OK [UIDVALIDITY 10] changed", b"NO [UIDNOTSTICKY] volatile",
])
async def test_untagged_change_during_fetch(update):
    session, _ = await examined(1, lambda _: (b"* " + update + b"\r\n" + _ONE, b"OK done"))
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(1)
    assert session.archive_selection_changed
    assert not session.archive_selection_intact
    await session.examine_folder(_FOLDER)
    assert session.archive_selection_intact


async def test_unstable_uids_never_use_cached_headers():
    session, sent = await examined(1, None, sticky=False)
    assert not session.archive_selection_changed
    assert not session.archive_selection_intact
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(1)
    assert not sent


async def test_expunge_after_flag_read_invalidates_followup_header_batch():
    session, sent = await examined(1, lambda _: (_ONE, b"OK done"))
    assert await session.archive_uid_flags(1) == {11: False}
    session.client.protocol.data_received(b"* 1 EXPUNGE\r\n")
    assert session.archive_selection_changed
    assert not session.archive_selection_intact
    with pytest.raises(IMAPReceiptOrderUnavailable):
        await session.archive_uid_flags(1)
    assert len(sent) == 1
