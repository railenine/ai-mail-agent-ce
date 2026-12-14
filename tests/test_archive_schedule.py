import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.mail import archive


@pytest.mark.asyncio
async def test_archive_cadence_push_during_scan_and_error_retry(monkeypatch):
    clock = 0
    wakeup = asyncio.Event()
    starts = []

    @asynccontextmanager
    async def session():
        yield object()

    async def scan(*args):
        nonlocal clock
        starts.append(clock)
        if len(starts) == 1:
            clock += 8
        elif len(starts) == 2:
            clock += 7
            wakeup.set()
            wakeup.set()
        elif len(starts) == 3:
            clock += 40
        elif len(starts) == 4:
            clock += 1
            wakeup.set()
            archive.archive_status["state"] = "error"
        else:
            raise asyncio.CancelledError

    async def sleep(seconds):
        nonlocal clock
        clock += seconds

    async def wait_for(awaitable, timeout):
        if wakeup.is_set():
            return await awaitable
        awaitable.close()
        await sleep(timeout)
        raise TimeoutError

    monkeypatch.setattr(archive, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock),
        sleep=sleep, wait_for=wait_for,
    ))
    monkeypatch.setattr(archive, "AsyncSessionLocal", session)
    monkeypatch.setattr(archive, "sync_imap_archive", scan)
    monkeypatch.setattr(archive, "archive_status", {"state": "ready", "errors": 0})
    client = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await archive.archive_worker(client, "unused", wakeup)
    assert starts == [0, 30, 39, 81, 112]
    assert client.disconnect.await_count == 5


@pytest.mark.asyncio
async def test_inbox_signal_wakes_sleeping_archive_and_cancellation_disconnects(monkeypatch):
    wakeup = asyncio.Event()
    first = asyncio.Event()
    second = asyncio.Event()

    @asynccontextmanager
    async def session():
        yield object()

    async def scan(*args):
        if first.is_set():
            second.set()
            await asyncio.Event().wait()
        first.set()

    monkeypatch.setattr(archive, "_MIN_SCAN_PAUSE", 0)
    monkeypatch.setattr(archive, "archive_status", {"state": "ready", "errors": 0})
    monkeypatch.setattr(archive, "AsyncSessionLocal", session)
    monkeypatch.setattr(archive, "sync_imap_archive", scan)
    client = AsyncMock()
    worker = asyncio.create_task(archive.archive_worker(client, "unused", wakeup))
    try:
        await asyncio.wait_for(first.wait(), 1)
        wakeup.set()
        await asyncio.wait_for(second.wait(), 1)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert client.disconnect.await_count == 2


@pytest.mark.asyncio
async def test_settings_change_interrupts_error_backoff(tmp_path, monkeypatch):
    changed = asyncio.Event()
    monkeypatch.setattr(archive, "archive_status", {"state":"error", "errors":1})
    client = AsyncMock()
    client.connect.side_effect = [OSError(), asyncio.CancelledError()]
    client.disconnect.side_effect = changed.set
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(archive.archive_worker(client, tmp_path, settings_changed=changed), 2)
    assert client.connect.await_count == 2
