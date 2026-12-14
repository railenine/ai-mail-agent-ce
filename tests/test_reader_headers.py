from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.utils import getaddresses
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import EmailReaderHeaders, get_db, get_engine, init_db
from src.db.archive_models import AgentFolder, EmailMailbox
from src.db.models import Email, Thread
from src.mail import monitor
from src.mail.folder_browse import parse_folder_messages
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient
from src.main import app


BASE = "/api/workspace"
NOW = datetime(2026, 11, 27, tzinfo=UTC)
FROM = "sender@example.test"
ROOT = "<reader-root@example.test>"
REPLY = "<reader-reply@example.test>"
BLIND = "blind@example.test"
LEGACY = ["First <untagged@example.test>", "Second <ambiguous@example.test>"]
LOSSY_MONITOR_RECIPIENTS = ["lookalike@example.test, Operations <actual@example.test>"]

ROOT_RAW = (
    b"From: sender@example.test\r\n"
    b"Subject: =?UTF-8?Q?Caf=C3=A9?=\r\n\tplan\r\n"
    b"Message-ID: <reader-root@example.test>\r\n"
    b'To: "Doe, Jane" <jane@example.test>,\r\n'
    b" =?UTF-8?Q?Jos=C3=A9?= <jose@example.test>\r\n"
    b"To: alias@example.test\r\n"
    b"Cc: Finance <finance@example.test>\r\n"
    b"Cc: helper@example.test\r\n"
    b"Bcc: blind@example.test\r\n"
    b"\r\nFirst fixture body."
)
REPLY_RAW = (
    b"From: other@example.test\r\n"
    b"Subject: Re: Revised plan\r\n"
    b"Message-ID: <reader-reply@example.test>\r\n"
    b"References: <reader-root@example.test>\r\n"
    b"Cc: reply-recipient@example.test\r\n"
    b"Bcc: blind@example.test\r\n"
    b"\r\nSecond fixture body."
)
LONG_SUBJECT = "Re: " + "Schedule " * 60 + "full original tail"
ARCHIVE_REPLY_RAW = REPLY_RAW.replace(b"Re: Revised plan", LONG_SUBJECT.encode("ascii"), 1)
MONITOR_RAW = (
    b"From: monitor-sender@example.test\r\n"
    b"Subject: =?UTF-8?Q?Caf=C3=A9?= monitor subject\r\n"
    b"Message-ID: <new-monitor@example.test>\r\n"
    b"In-Reply-To: <reader-root@example.test>\r\n"
    b"To: =?UTF-8?Q?lookalike=40example.test=2C_Operations?= <actual@example.test>\r\n"
    b"To: alias@example.test\r\n"
    b"Cc: monitor-copy@example.test\r\n"
    b"Bcc: blind@example.test\r\n\r\nNew monitor body."
)
CUT_HEADERS = (
    b"From: sender@example.test\r\n"
    b"Subject: Cached preview\r\n"
    b"To: incomplete@example"
)
EXPECTED = {
    "First fixture body.": (
        # RFC header unfolding removes the line break, preserving the folding whitespace.
        "Café\tplan",
        ['"Doe, Jane" <jane@example.test>', "José <jose@example.test>", "alias@example.test"],
        ["Finance <finance@example.test>", "helper@example.test"],
    ),
    "Second fixture body.": (LONG_SUBJECT, [], ["reply-recipient@example.test"]),
}


def check_headers(message, expected):
    assert (message["subject"], message["to"], message["cc"]) == expected
    assert "bcc" not in message


def original_path(root, raw):
    digest = sha256(raw).hexdigest()
    path = root / digest[:2] / f"{digest}.eml"
    path.parent.mkdir(exist_ok=True)
    return path


@pytest_asyncio.fixture
async def reader_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "imap_move_enabled", False)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    @asynccontextmanager
    async def no_live_imap():
        pytest.fail("This scenario must not connect to live IMAP")
        yield

    monkeypatch.setattr(workspace, "imap_session", no_live_imap)
    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    root_path, reply_path, cut_path = (original_path(tmp_path, raw) for raw in (ROOT_RAW, ARCHIVE_REPLY_RAW, CUT_HEADERS))
    for path, raw in ((root_path, ROOT_RAW), (reply_path, ARCHIVE_REPLY_RAW), (cut_path, CUT_HEADERS)):
        path.write_bytes(raw)
    missing_path = original_path(tmp_path, b"missing")
    unreadable_path = original_path(tmp_path, b"unreadable")
    unreadable_path.mkdir()
    mismatch_path = original_path(tmp_path, b"different canonical original")
    mismatch_path.write_bytes(REPLY_RAW)
    try:
        await init_db(engine)
        async with sessions() as db:
            thread = Thread(subject="Thread title, not a message subject")
            folder = AgentFolder(
                name="Reader test",
                filters=[{"field": "sender", "operator": "contains", "value": FROM}],
            )
            db.add_all([thread, folder])
            await db.flush()
            root = Email(
                message_id=ROOT, thread_id=thread.id, subject="Stale DB root subject", sender=FROM,
                recipients=LEGACY, body_text="First fixture body.", received_at=NOW,
                imap_identifiers=[ROOT], raw_archive_path=str(root_path),
            )
            reply = Email(
                message_id=REPLY, thread_id=thread.id, subject=LONG_SUBJECT[:500], sender="other@example.test",
                recipients=LEGACY, body_text="Second fixture body.", received_at=NOW + timedelta(seconds=1),
                imap_identifiers=[ROOT, REPLY], raw_archive_path=str(reply_path),
            )
            unavailable = [
                Email(message_id=f"<legacy-{i}@example.test>", thread_id=thread.id,
                      subject=f"Saved subject {i}", sender=FROM, recipients=LEGACY,
                      body_text=f"Saved body {i}", received_at=NOW - timedelta(seconds=i),
                      raw_archive_path=str(path) if path else None, imap_identifiers=[ROOT])
                for i, path in enumerate((None, missing_path, unreadable_path, cut_path, mismatch_path), start=1)
            ]
            messages = [root, reply, *unavailable]
            monitor_only = Email(
                message_id="<monitor-only@example.test>", thread_id=thread.id,
                subject="Monitor original", sender="monitor-sender@example.test",
                recipients=LOSSY_MONITOR_RECIPIENTS,
                body_text="Monitor body", received_at=NOW - timedelta(minutes=1),
            )
            db.add_all([*messages, monitor_only])
            await db.flush()
            # Even a correctly associated row must lose to the canonical MIME,
            # or remain hidden when the configured original is unreadable.
            db.add_all([
                EmailReaderHeaders(email_id=entry.id, subject="Stale structured subject",
                                   to_addresses=["stale-to@example.test"], cc_addresses=["stale-cc@example.test"])
                for entry in (root, unavailable[2])
            ])
            db.add_all([
                EmailMailbox(email_id=message.id, folder="INBOX", uid_validity=92, uid=uid, last_seen_at=NOW)
                for uid, message in enumerate(messages, start=21)
            ])
            await db.commit()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            yield client, thread.id, folder.id, root.id, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("view", ["local", "archived IMAP", "agent folder"])
async def test_locally_served_reader_headers_use_only_each_original(reader_client, view):
    client, thread_id, folder_id, root_id, _ = reader_client
    if view == "local":
        response = await client.get(f"{BASE}/threads/thread-{thread_id}")
    elif view == "archived IMAP":
        response = await client.get(f"{BASE}/folders/messages", params={"path": "INBOX", "uid_validity": 92, "uids": "21"})
    else:
        response = await client.get(f"{BASE}/agent-folders/{folder_id}/threads/{root_id}/messages")
    assert response.status_code == 200, response.text
    assert BLIND not in response.text
    data = response.json()
    messages = {item["body_text"]: item for item in (data if view == "local" else data["messages"])}
    if view == "local":
        check_headers(messages.pop("Monitor body"), ("Monitor original", None, None))
    assert set(messages) == {*EXPECTED, *(f"Saved body {i}" for i in range(1, 6))}
    for body, expected in EXPECTED.items():
        check_headers(messages[body], expected)
    for i in range(1, 6):
        check_headers(messages[f"Saved body {i}"], (f"Saved subject {i}", None, None))


@pytest.mark.asyncio
async def test_live_reader_serializes_each_messages_headers_without_archive_substitution(monkeypatch, reader_client):
    client, *_ = reader_client
    response_literals = []
    for uid, raw, total in [
        (21, ROOT_RAW, len(ROOT_RAW)),
        (22, REPLY_RAW, len(REPLY_RAW) + 100),
        (23, CUT_HEADERS, len(CUT_HEADERS) + 100),
    ]:
        response_literals.extend([
            f"{uid} FETCH (UID {uid} FLAGS () RFC822.SIZE {total} BODY[]<0> {{{len(raw)}}}".encode(),
            raw,
            b")",
        ])

    async def browse(uids):
        return parse_folder_messages(response_literals, uids)

    async def list_folders():
        return [MailboxFolder("INBOX", "/", True)]

    async def examine(folder):
        return 92, 3

    async def no_more_headers(*args):
        return [], False

    @asynccontextmanager
    async def imap():
        yield SimpleNamespace(
            list_folders=list_folders, examine_folder=examine, browse_folder_messages=browse,
            sender_headers=no_more_headers, find_thread_headers=no_more_headers,
        )

    monkeypatch.setattr(workspace, "imap_session", imap)
    response = await client.get(f"{BASE}/folders/messages", params={
        "path": "INBOX", "uid_validity": 92, "uids": "21,22,23", "live_only": "true",
    })
    assert response.status_code == 200, response.text
    assert BLIND not in response.text
    messages = {item["uid"]: item for item in response.json()["messages"]}
    assert set(messages) == {21, 22, 23}
    check_headers(messages[21], EXPECTED["First fixture body."])
    # BODY.PEEK may truncate the body without affecting complete headers.
    assert messages[22]["truncated"]
    check_headers(messages[22], ("Re: Revised plan", *EXPECTED["Second fixture body."][1:]))
    assert messages[23]["truncated"]
    assert messages[23]["to"] is None and messages[23]["cc"] is None


@pytest.mark.asyncio
async def test_monitor_records_structured_headers_from_original_mime(monkeypatch, reader_client):
    client, thread_id, _, _, sessions = reader_client
    imap = IMAPClient("fixture.invalid", 993, "fixture", "")
    imap.client = SimpleNamespace(fetch=AsyncMock(
        return_value=SimpleNamespace(result="OK", lines=[b"1 FETCH", MONITOR_RAW]),
    ))
    monkeypatch.setattr(monitor, "AsyncSessionLocal", sessions)
    message = await imap.fetch_message("1")
    assert message is not None
    # Reparsing the legacy flattened string mistakes part of the name for a mailbox.
    assert [address for _, address in getaddresses(message["recipients"][:1])] == [
        "lookalike@example.test", "actual@example.test",
    ]
    await monitor.EmailMonitor(imap)._process_message(message)

    async with sessions() as db:
        captured = (await db.scalars(select(EmailReaderHeaders).join(Email).where(
            Email.message_id == "<new-monitor@example.test>",
        ))).one()
    expected_to = ['"lookalike@example.test, Operations" <actual@example.test>', "alias@example.test"]
    expected_cc = ["monitor-copy@example.test"]
    assert (captured.subject, captured.to_addresses, captured.cc_addresses) == ("Café monitor subject", expected_to, expected_cc)

    response = await client.get(f"{BASE}/threads/thread-{thread_id}")
    assert response.status_code == 200, response.text
    assert BLIND not in response.text
    detail = next(item for item in response.json() if item["body_text"] == "New monitor body.")
    check_headers(detail, ("Café monitor subject", expected_to, expected_cc))
