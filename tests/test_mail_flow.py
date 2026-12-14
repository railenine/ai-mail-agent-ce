import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import get_db, get_engine, init_db
from src.db.models import Email
from src.mail.imap_client import IMAPClient
from src.mail.monitor import EmailMonitor
from src.main import app


@pytest.mark.asyncio
async def test_retired_panel_bookmarks_and_api():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        headers={"sec-fetch-site": "same-origin"},
    ) as client:
        bookmark = await client.get("/static/index.html")
        assert bookmark.status_code == 307 and bookmark.headers["location"] == "/"
        assert (await client.get("/static/index.js")).status_code == 404
        for action in ("generate", "translate"):
            assert (await client.post(f"/api/drafts/{action}", json={})).status_code == 404
        page = await client.get("/")
        assert page.status_code == 200 and "/static/mail-workspace.js" in page.text
        assert "Прототип · тестовые данные" not in page.text
        assert 'id="taskDialog"' not in page.text


@pytest.mark.asyncio
async def test_incoming_email_appears_in_api(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr("src.mail.monitor.AsyncSessionLocal", sessions)

    async def test_db():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
    imap = Mock(spec=IMAPClient)
    imap.fetch_new_messages.return_value = [{
        "message_id": "<test@example.com>",
        "subject": "Confirm the meeting",
        "sender": "test@example.com",
        "recipients": ["inbox@example.com"],
        "body_text": "Please confirm the meeting.",
    }]

    try:
        await init_db(engine)
        wakeup = asyncio.Event()
        monitor = EmailMonitor(imap, archive_wakeup=wakeup)
        await monitor._check_new_messages()
        assert wakeup.is_set()
        wakeup.clear()
        await monitor._check_new_messages()  # IMAP remains unread; do not import twice.
        assert not wakeup.is_set()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
            headers={"sec-fetch-site": "same-origin"},
        ) as client:
            listing = await client.get("/api/emails/")
            assert listing.status_code == 200
            assert listing.json()["total"] == 1
            email = listing.json()["emails"][0]
            assert email["thread_id"] is not None

    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_idle_finishes_before_fetching_new_mail():
    imap = IMAPClient("test.example.com", 993, "test", "test")
    idle = asyncio.get_running_loop().create_future()
    imap.client = SimpleNamespace(
        idle_start=AsyncMock(return_value=idle),
        wait_server_push=AsyncMock(return_value=[b"3 EXISTS"]),
        has_pending_idle=Mock(return_value=True),
        idle_done=Mock(side_effect=lambda: idle.set_result(SimpleNamespace(result="OK"))),
        timeout=1,
    )

    async def check_messages():
        imap.client.idle_done.assert_called_once()
        assert idle.done()

    callback = AsyncMock(side_effect=check_messages)
    from src.mail.events import MailEvents
    events = MailEvents()
    streams = [events.stream(), events.stream()]
    for stream in streams:
        assert "event: sync" in await anext(stream)
    await imap.idle(callback, timeout=1, on_change=events.changed)
    callback.assert_awaited_once()
    for stream in streams:
        assert "event: sync" in await asyncio.wait_for(anext(stream), 1)
        await stream.aclose()
    assert not events.listeners


@pytest.mark.asyncio
async def test_monitor_reconnects_after_tcp_drop_during_idle():
    attempts = 0
    resumed = asyncio.Event()
    handlers = set()

    async def serve_imap(reader, writer):
        handlers.add(asyncio.current_task())
        nonlocal attempts
        attempts += 1
        attempt = attempts
        searches = 0
        try:
            writer.write(b"* OK Test IMAP ready\r\n")
            while line := await reader.readline():
                tag, _, command = line.strip().partition(b" ")
                command = command.split(b" ", 1)[0].upper()
                if command == b"CAPABILITY":
                    writer.write(b"* CAPABILITY IMAP4rev1 IDLE\r\n")
                elif command == b"SEARCH":
                    searches += 1
                    writer.write(b"* SEARCH\r\n")
                    if attempt == 2 and searches == 2:
                        resumed.set()
                elif command == b"IDLE":
                    writer.write(b"+ idling\r\n")
                    await writer.drain()
                    if attempt == 1:
                        writer.transport.abort()
                        return
                    if searches == 1:
                        writer.write(b"* 1 EXISTS\r\n")
                        await writer.drain()
                    if await reader.readline() != b"DONE\r\n":
                        return
                elif command == b"LOGOUT":
                    writer.write(b"* BYE Logging out\r\n" + tag + b" OK Done\r\n")
                    await writer.drain()
                    return
                writer.write(tag + b" OK Done\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(serve_imap, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    imap = IMAPClient("127.0.0.1", port, "test", "test", use_ssl=False)
    archive_wakeup = asyncio.Event()
    monitor = EmailMonitor(imap, archive_wakeup=archive_wakeup)
    async with server:
        await monitor.start()
        try:
            await asyncio.wait_for(resumed.wait(), timeout=5)
            await asyncio.wait_for(archive_wakeup.wait(), timeout=1)
            assert attempts == 2
            assert monitor.is_running
            assert imap.is_connected
        finally:
            await monitor.stop()
            await asyncio.gather(*handlers, return_exceptions=True)
    assert not monitor.is_running
    assert not imap.is_connected


@pytest.mark.asyncio
async def test_import_joins_threads_by_ancestor_and_topic_sender(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr("src.mail.monitor.AsyncSessionLocal", sessions)
    imap = Mock(spec=IMAPClient)

    def msg(mid, subject, sender, parents=()):
        return {"message_id": mid, "subject": subject, "sender": sender,
                "recipients": ["inbox@example.com"], "body_text": "x", "parents": list(parents)}

    try:
        await init_db(engine)
        monitor = EmailMonitor(imap)
        imap.fetch_new_messages.return_value = [
            msg("<a@x>", "Тест imap", "Sender <sender@example.com>"),
            msg("<b@x>", "Re: ТЕСТ  IMAP", "sender@example.com"),
            msg("<c@x>", "Тест imap", "other@example.com"),
            msg("<d@x>", "Совсем другая тема", "sender@example.com", ["<a@x>"]),
        ]
        await monitor._check_new_messages()
        async with sessions() as db:
            rows = dict((await db.execute(select(Email.message_id, Email.thread_id))).all())
        assert rows["<a@x>"] == rows["<b@x>"] == rows["<d@x>"]
        assert rows["<c@x>"] != rows["<a@x>"]
    finally:
        await engine.dispose()
