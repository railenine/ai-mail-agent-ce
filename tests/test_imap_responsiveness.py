"""Responsiveness must not alter IMAP command windows or selection checks."""

import asyncio
from types import SimpleNamespace
import threading
from unittest.mock import AsyncMock

import pytest

from src.mail import imap_client as imap
from tests.test_archive_uid_flags import examined

pytestmark = pytest.mark.asyncio


async def test_large_header_response_decoded_in_complete_chunks(monkeypatch):
    main = threading.get_ident()
    decode = imap.parse_header_literals
    batches = []

    def observe(batch):
        assert threading.get_ident() != main
        batches.append(len(batch))
        return decode(batch)

    monkeypatch.setattr(imap, "parse_header_literals", observe)
    n = 75
    rows = []
    for uid in range(n, 0, -1):
        raw = f"Subject: item {uid}\r\nFrom: test@example.test\r\n\r\n".encode()
        # UID may appear after the literal. Extra unsolicited lines must not
        # shift chunk boundaries or become part of the next message.
        rows.extend([f"* {uid} FETCH (BODY[HEADER] {{{len(raw)}}}\r\n".encode(),
                     raw, f" UID {uid})\r\n".encode(), b"* 4 FETCH (FLAGS ())\r\n"])
    client, sent = await examined(n, lambda _: (b"".join(rows), b"OK done"))
    headers = await client.all_folder_headers(n)
    assert [(h.uid, h.subject) for h in headers] == [(uid, f"item {uid}") for uid in range(1, n + 1)]
    assert len(sent) == 1 and sent[0].startswith(b"FETCH 1:75 ")
    assert len(batches) > 1 and max(batches) <= imap._HEADER_CHUNK


async def test_flag_chunks_check_duplicates_and_revalidate_selection(monkeypatch):
    main = threading.get_ident()
    n = 500
    rows = [f"* {i} FETCH (UID {i} FLAGS ())\r\n".encode() for i in range(n, 0, -1)]
    decode = imap._flag_rows
    batches = []

    def observe(lines, start, stop):
        assert threading.get_ident() != main
        batches.append(len(lines))
        return decode(lines, start, stop)

    monkeypatch.setattr(imap, "_flag_rows", observe)
    client, sent = await examined(n, lambda _: (b"".join(rows), b"OK done"))
    assert await client.archive_uid_flags(n) == dict.fromkeys(range(1, n + 1), True)
    assert sent == [b"FETCH 1:500 (UID FLAGS)"]
    assert len(batches) > 1 and max(batches) <= imap._FLAG_CHUNK

    rows[-1] = rows[0]
    with pytest.raises(imap.IMAPReceiptOrderUnavailable):
        await client.archive_uid_flags(n)
    rows[-1] = b"* 1 FETCH (UID 1 FLAGS ())\r\n"

    work = imap.run_mail_work

    async def invalidate(fn, *args):
        result = await work(fn, *args)
        client.client.protocol.archive_invalidated = True
        return result

    monkeypatch.setattr(imap, "run_mail_work", invalidate)
    with pytest.raises(imap.IMAPReceiptOrderUnavailable):
        await client.archive_uid_flags(n)


async def test_cancelled_body_decode_cannot_modify_next_image_budget(monkeypatch):
    client = imap.IMAPClient("example.invalid", 993, "", "")
    client.client = SimpleNamespace(uid=AsyncMock(return_value=SimpleNamespace(result="OK", lines=[b"done"])))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    done = asyncio.Event()
    remaining = client.image_budget.remaining

    def decode(lines, uids, *, budget):
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=3)
        budget.remaining = 0
        loop.call_soon_threadsafe(done.set)
        return []

    monkeypatch.setattr(imap, "parse_folder_messages", decode)
    task = asyncio.create_task(client.browse_folder_messages({7}))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    await asyncio.wait_for(done.wait(), 2)
    assert client.image_budget.remaining == remaining
