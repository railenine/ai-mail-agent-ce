import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import mail_search as api
from src.api import panel_login, workspace_reader
from src.db import AgentFolder, ArchivedFolderMembership, Email, EmailMailbox, EmailReaderHeaders, get_engine, init_db
from src.db.archive_models import LiveMailMark
from src.mail.folders import MailboxFolder
from src.mail import imap_search
from src.mail.imap_client import IMAPClient
from src.mail.imap_search import live_page, search_window
from src.mail.message_marks import account_key
from src.main import app


@pytest_asyncio.fixture
async def database():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            yield db
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_archive_body_recipients_folder_retention_and_stable_pages(database):
    db = database
    then = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(1, 65):
        db.add(Email(id=i, message_id=f"<{i}@example.test>", sender="author@example.test", recipients=[],
                     subject=f"Subject {i}", body_text="общее", received_at=then,
                     is_favorite=i == 1, is_read=True, raw_archive_path=f"{i}.eml" if i > 1 else None,
                     archive_trashed_at=then if i == 64 else None))
    await db.flush()
    db.add_all([ArchivedFolderMembership(email_id=i, folder="Закупки", is_read=(i > 2)) for i in range(1, 63)])
    db.add(EmailReaderHeaders(email_id=1, cc_addresses=["Дарья <d@example.test>"], to_addresses=["c@test"]))
    await db.commit()
    folder = dict(scope="folder", source="archive", path="Закупки")
    rows, after, _ = await api.archive_page(db, api.Search(**folder, q="ОБЩЕЕ", limit=50), None)
    assert [r["archive_id"] for r in rows] == list(range(62, 12, -1))
    db.add(Email(message_id="<new@test>", sender="sender", body_text="общее", received_at=then + timedelta(days=3)))
    await db.commit()
    rows, end, _ = await api.archive_page(db, api.Search(**folder, q="ОБЩЕЕ", limit=50), after)
    assert [r["archive_id"] for r in rows] == list(range(12, 0, -1)) and end is None
    old = rows[-1]
    assert old["legacy_key"] == "email-1" and old["folder"] == "Закупки"
    hits, _, _ = await api.archive_page(db, api.Search(**folder, q="ОБЩЕЕ", filter="unread"), None)
    assert [r["archive_id"] for r in hits] == [2, 1]
    hits, _, _ = await api.archive_page(db, api.Search(scope="archive", q="ДАРЬЯ", filter="favorite"), None)
    assert [r["archive_id"] for r in hits] == [1] and hits[0]["cc"] == ["Дарья <d@example.test>"]
    hits, _, _ = await api.archive_page(db, api.Search(scope="archive", q="%_"), None)
    assert hits == []
    virtual = AgentFolder(name="Автор", match="all", flatten_threads=True, filters=[
        {"field": "sender", "operator": "contains", "value": "author@"},
        {"field": "text", "operator": "contains", "value": "ОбщеЕ"}])
    db.add(virtual)
    await db.commit()
    hits, _, _ = await api.archive_page(db, api.Search(scope="folder", source="archive", agent_folder_id=virtual.id,
                                                        q="ДАРЬЯ"), None)
    assert [r["archive_id"] for r in hits] == [1]


class SearchSession:
    def __init__(self):
        self.client = SimpleNamespace(protocol=SimpleNamespace(capabilities={"LITERAL+"}), uid_search=AsyncMock())
        self._connection_lost = asyncio.Event()
        self.reader_identity_intact = True
        self.last_examine_uidnext = 100
        self.examine_reader_folder = AsyncMock(return_value=(88, 3))
        self.list_reader_folders = AsyncMock(return_value=(False, [MailboxFolder("INBOX", "/", True, b"INBOX")]))
        self.browse_reader_headers = AsyncMock(side_effect=lambda uids: [
            dict(uid=uid, subject=f"Subject {uid}", sender="a@test", received_at=None, unread=True) for uid in uids])
        self.uids = (3, 5, 6)

    async def _bounded_folder_response(self, operation, *args, **kwargs):
        await operation()
        criteria = self.client.uid_search.call_args.args
        low, high = map(int, criteria[1].split(":"))
        matched = b" ".join(str(i).encode() for i in self.uids if low <= i <= high)
        return SimpleNamespace(result="OK", lines=[matched, b"Done"])


@pytest.mark.asyncio
async def test_visible_html_candidates_and_continuation(database, monkeypatch):
    db = database
    now = datetime.now(UTC)
    for i, html in enumerate((
        "<div>Итог: с&#x43e;<strong>глас</strong>овано.</div>",
        '<p title="согласовано">Идёт проверка.</p>',
        "<style>/* согласовано */</style>",
        '<img alt="согласовано" src="cid:test">',
    ), 1):
        db.add(Email(id=i, message_id=f"<html-{i}@test>", sender="test@example.test", body_html=html, received_at=now))
    await db.commit()
    monkeypatch.setattr(api, "HTML_PER_PAGE", 2)
    req = api.Search(scope="archive", q="СОГЛАСОВАНО")
    hits, cursor, partial = await api.archive_page(db, req, None)
    assert hits == [] and cursor and not partial
    hits, cursor, partial = await api.archive_page(db, req, cursor)
    assert [r["archive_id"] for r in hits] == [1] and cursor is None and not partial
    assert hits[0]["preview"] == "Итог: согласовано."


@pytest.mark.asyncio
async def test_search_indicators_use_only_the_matching_message(database, monkeypatch):
    db = database
    for key, part in [(1, None), (2, 0), (3, None)]:
        db.add(Email(id=key, sender="test@example.test", message_id=f"<{key}@test>", subject="Order",
                     attachments_metadata=[{"filename": "file.png", "content_type": "image/png",
                                            "download_part_id": part, "path": "/private/file.png"}]))
    await db.flush()
    db.add(EmailMailbox(email_id=2, folder="INBOX", uid_validity=88, uid=5, last_seen_at=datetime.now(UTC)))
    await db.commit()
    page = await api.search_messages(api.Search(scope="archive", q="Order"), Response(), db)
    assert {hit["archive_id"] for hit in page["results"] if hit["has_attachments"]} == {2}
    assert all("attachments_metadata" not in hit for hit in page["results"])
    imap = SearchSession()
    live = AsyncMock(return_value={3})
    monkeypatch.setattr(imap_search, "live_attachment_uids", live)
    hits, _, _ = await live_page(db, imap, api.Search(scope="imap", q="Order"), None)
    live.assert_awaited_once_with(imap, {3, 6})
    assert {hit["uid"] for hit in hits if hit["has_attachments"]} == {3, 5}


@pytest.mark.asyncio
async def test_live_literal_paging_local_stars_and_epoch(database):
    db = database
    imap = SearchSession()
    req = api.Search(scope="imap", q="Заявка", filter="unread", limit=2)
    hits, cursor, partial = await live_page(db, imap, req, None)
    assert [r["uid"] for r in hits] == [6, 5] and not partial
    imap.client.uid_search.assert_awaited_once_with("UID", "1:99", "UNSEEN", "TEXT", "{12+}\r\nЗаявка", charset="UTF-8")
    assert hits[0]["archive_id"] is None and (hits[0]["folder"], hits[0]["uid_validity"]) == ("INBOX", 88)
    hits, end, _ = await live_page(db, imap, req, cursor)
    assert [r["uid"] for r in hits] == [3] and end is None
    imap.examine_reader_folder.return_value = (89, 3)
    with pytest.raises(HTTPException) as changed:
        await live_page(db, imap, req, cursor)
    assert changed.value.status_code == 409
    imap.examine_reader_folder.return_value = (88, 3)
    db.add(Email(id=90, message_id="<star@test>", sender="star", is_favorite=True))
    await db.flush()
    now = datetime.now(UTC)
    db.add(EmailMailbox(email_id=90, folder="INBOX", uid_validity=88, uid=6, last_seen_at=now))
    for uid, epoch in [(3, 88), (5, 87)]:
        db.add(LiveMailMark(account=account_key(), folder="INBOX", epoch=epoch, uid=uid, is_favorite=True,
                            subject="s", sender="a", received_at=now, unread=True))
    await db.commit()
    req = api.Search(scope="folder", source="imap", collection="favorites", q="tag", filter="unread")
    hits, end, _ = await live_page(db, imap, req, None)
    assert [(r["uid"], r["archive_id"], r["is_favorite"]) for r in hits] == [(6, 90, True), (3, None, True)]
    assert end is None
    await search_window(imap, 'a"b\\c', 1, 99, False)
    imap.client.uid_search.assert_awaited_with("UID", "1:99", "TEXT", '"a\\"b\\\\c"', charset=None)


def test_query_validation_and_cursor_binding():
    with pytest.raises(ValidationError):
        api.Search(scope="imap", q="literal\r\nNEXT")
    with pytest.raises(ValidationError):
        api.Search(scope="folder", source="archive", q="a")
    all_hits = api.Search(scope="archive", q="a")
    token = api.encode_cursor(["2026-01-01", 42], api.cursor_key(all_hits))
    assert api.decode_cursor(token, api.cursor_key(all_hits)) == ["2026-01-01", 42]
    with pytest.raises(HTTPException) as err:
        api.decode_cursor(token, api.cursor_key(all_hits.model_copy(update={"filter": "favorite"})))
    assert err.value.status_code == 409


@pytest.mark.asyncio
async def test_sparse_live_folders_page_by_message_count(database, monkeypatch):
    session = SearchSession()
    session.uids = (7, 10000000, 50000000)
    session.last_examine_uidnext = 100000000
    monkeypatch.setattr(imap_search, "UID_WINDOW", 2)
    session.client.fetch = AsyncMock(return_value=SimpleNamespace(result="OK", lines=[b"2 FETCH (UID 10000000)", b"Done"]))
    async def bounded(operation, *args, **kwargs):
        response = await operation()
        if response is session.client.uid_search.return_value:
            low, high = map(int, session.client.uid_search.call_args.args[1].split(":"))
            matches = b" ".join(str(i).encode() for i in session.uids if low <= i <= high)
            return SimpleNamespace(result="OK", lines=[matches, b"Done"])
        return response
    session._bounded_folder_response = bounded
    req = api.Search(scope="imap", q="text", limit=3)
    hits, end, _ = await live_page(database, session, req, None)
    assert [r["uid"] for r in hits] == [50000000, 10000000, 7] and end is None
    session.client.fetch.assert_awaited_once_with("2", "(UID)")
    assert session.client.uid_search.await_count == 2
    session.client.protocol.capabilities = {"LITERAL-"}
    await search_window(session, "🟠" * 256, 1, 10, False)
    assert session.client.uid_search.call_args.args[-1].startswith("{1024+}\r\n")


MESSAGE_URL = "/api/workspace/search/message"
IMAP_HIT = {"path": "INBOX", "uid_validity": 88, "uid": 5}
HTML = '<p>Single hit</p><img src="cid:picture"><script>danger()</script>'


@pytest.mark.asyncio
async def test_search_endpoint_rejects_anonymous_requests():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost") as client:
        response = await client.post("/api/workspace/search", json={"scope":"archive","q":"letter"})
        assert (await client.get(MESSAGE_URL, params={"email_id": 1})).status_code in {401, 403}
    assert response.status_code in {401, 403}


def original_mail():
    mail = EmailMessage(policy=policy.SMTP)
    mail["Subject"] = "One message"
    mail["From"] = "a@example.test"
    mail["To"] = "b@example.test"
    mail["Cc"] = "c@example.test"
    mail.set_content(HTML, subtype="html")
    mail.add_related(b"\x89PNG\r\n\x1a\n" + bytes(32), maintype="image", subtype="png", cid="<picture>")
    mail.add_attachment(b"Text", maintype="text", subtype="plain", filename="report.txt")
    return mail.as_bytes()


@pytest_asyncio.fixture
async def panel(database, monkeypatch, tmp_path):
    monkeypatch.setitem(app.dependency_overrides, api.get_db, lambda: database)
    monkeypatch.setattr(api.settings, "app_auth_enabled", True)
    monkeypatch.setattr(api.settings, "imap_enabled", True)
    monkeypatch.setattr(api.settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))

    def forbidden(*args, **kwargs):
        pytest.fail("Single-message reads must never connect to real IMAP or resolve a thread")

    for name in ("imap_session", "indexed_branch", "linked_thread_headers", "load_thread", "archived_groups"):
        monkeypatch.setattr(api.workspace, name, forbidden)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                                 headers={"Sec-Fetch-Site": "same-origin"}) as client:
        yield client


def single(response):
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    data = response.json()
    assert data["partial"] is False
    message, = data["messages"]
    return message


def assert_mime(message):
    assert message["has_attachments"] and "report.txt" in message["attachments"]
    assert "data:image/png;base64," in message["formatted"]["html_with_media"]
    assert "Single hit" in message["formatted"]["html"] and "<script" not in message["formatted"]["html"]
    assert message["to"] == ["b@example.test"] and message["cc"] == ["c@example.test"]


@pytest.mark.asyncio
async def test_exact_archive_message_across_views_without_thread(panel, database, tmp_path):
    db = database
    raw = original_mail()
    digest = sha256(raw).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir()
    path.write_bytes(raw)
    db.add_all([
        Email(id=1, message_id="<one@test>", sender="one", body_text="Original", body_html=HTML,
              raw_archive_path=str(path), attachments_metadata=[{"filename": "report.txt", "download_part_id": 1}],
              is_favorite=True, follow_up="in_progress"),
        Email(id=2, message_id="<two@test>", sender="legacy", body_text="Detached", is_read=False),
        Email(id=3, message_id="<three@test>", sender="deleted", archive_trashed_at=datetime.now(UTC)),
    ])
    await db.flush()
    db.add_all([
        ArchivedFolderMembership(email_id=1, folder="Закупки", is_read=True),
        ArchivedFolderMembership(email_id=3, folder="Закупки", is_read=False),
        EmailMailbox(email_id=1, folder="INBOX", uid_validity=88, uid=5, last_seen_at=datetime.now(UTC), is_read=False),
        EmailReaderHeaders(email_id=2, subject="Legacy title", to_addresses=["to@test"]),
    ])
    await db.commit()
    hit = single(await panel.get(MESSAGE_URL, params={"email_id": 1, "path": "Закупки"}))
    assert hit["archive_id"] == 1 and hit["folder"] == "Закупки" and hit["uid"] is None
    assert not hit["unread"] and hit["is_favorite"] and hit["follow_up"] == "in_progress"
    assert hit["original_available"] and hit["attachment_downloads"][0]["original_sha256"] == digest
    assert hit["body_text"] == "Original"
    assert_mime(hit)
    for _ in range(2):
        hit = single(await panel.get(MESSAGE_URL, params={"email_id": 1}))
        assert hit["folder"] == "INBOX" and hit["uid"] == 5 and hit["unread"]
    virtual = AgentFolder(name="Автор", match="all", flatten_threads=True, filters=[
        {"field": "sender", "operator": "contains", "value": "legacy"}])
    db.add(virtual)
    await db.commit()
    result = await panel.post("/api/workspace/search", json={
        "scope": "folder", "source": "archive", "agent_folder_id": virtual.id, "q": "Detached",
    })
    result.raise_for_status()
    found, = result.json()["results"]
    legacy = single(await panel.get(MESSAGE_URL, params={"email_id": found["archive_id"]}))
    assert legacy["archive_id"] == 2 and legacy["folder"] is None and not legacy["original_available"]
    assert legacy["body_text"] == "Detached" and legacy["subject"] == "Legacy title" and legacy["unread"]
    for query in [{"email_id": 1, "path": "Other"}, {"email_id": 2, "path": "INBOX"}, {"email_id": 3},
                  {"email_id": 3, "path": "Закупки"}, {"email_id": 4}]:
        assert (await panel.get(MESSAGE_URL, params=query)).status_code == 404


@pytest.fixture
def live_reader(panel, monkeypatch):
    session = SearchSession()
    session.client.uid = AsyncMock()
    session.returned_uid = 5
    session.flags = b""

    async def fetch(operation, *args, **kwargs):
        await operation()
        raw = original_mail()
        prefix = f"1 FETCH (UID {session.returned_uid} FLAGS (".encode() + session.flags
        prefix += f") RFC822.SIZE {len(raw)} BODY[]<0> {{{len(raw)}}}".encode()
        return SimpleNamespace(result="OK", lines=[prefix, raw, b")", b"Done"])

    session._bounded_folder_response = fetch
    session.peek_reader_message = IMAPClient.peek_reader_message.__get__(session)

    @asynccontextmanager
    async def open_session():
        yield session

    monkeypatch.setattr(api.workspace, "imap_session", open_session)
    return session


@pytest.mark.asyncio
async def test_exact_live_message_uses_one_peek_and_issues_read_binding(panel, live_reader, database):
    database.add(LiveMailMark(account=account_key(), folder="INBOX", epoch=88, uid=5, is_favorite=True,
                              follow_up="todo", subject="s", sender="a", received_at=datetime.now(UTC), unread=True))
    await database.commit()
    hit = single(await panel.get(MESSAGE_URL, params=IMAP_HIT))
    assert hit["observed_location"] == {"folder": "INBOX", "uid": 5, "uid_validity": 88}
    binding = workspace_reader.read_body_selector(hit["read_binding"], workspace_reader.read_flag_key())
    assert binding.location == hit["observed_location"]
    assert hit["archive_id"] is None and hit["unread"] and hit["is_favorite"] and hit["follow_up"] == "todo"
    assert not hit["body_binding"] and "Single hit" in hit["body_text"]
    assert_mime(hit)
    assert hit["live_attachments"][0]["filename"] == "report.txt"
    live_reader.client.uid.assert_awaited_once()
    command, uid, attrs = live_reader.client.uid.call_args.args
    assert (command, uid) == ("FETCH", "5") and "BODY.PEEK[]" in attrs
    live_reader.client.uid_search.assert_not_called()
    live_reader.browse_reader_headers.assert_not_called()


@pytest.mark.asyncio
async def test_exact_live_message_fails_closed(panel, live_reader, monkeypatch):
    for change, status in [({"path": "Missing"}, 404), ({"uid_validity": 89}, 409)]:
        assert (await panel.get(MESSAGE_URL, params=IMAP_HIT | change)).status_code == status
    live_reader.client.uid.assert_not_called()
    live_reader.returned_uid = 9
    assert (await panel.get(MESSAGE_URL, params=IMAP_HIT)).status_code == 404
    live_reader.returned_uid = 5
    live_reader.flags = rb"\Deleted"
    assert (await panel.get(MESSAGE_URL, params=IMAP_HIT)).status_code == 404
    monkeypatch.setattr(api.settings, "imap_enabled", False)
    assert (await panel.get(MESSAGE_URL, params=IMAP_HIT)).status_code == 503


@pytest.mark.asyncio
async def test_exact_search_requires_one_valid_selector(panel):
    for query in [{}, {"email_id": 0}, {"uid": 5}, {"path": "INBOX", "uid": 5}, IMAP_HIT | {"email_id": 1},
                  IMAP_HIT | {"uid_validity": 2**32}, IMAP_HIT | {"uid": 0}, {"email_id": 1, "path": "A\nB"},
                  [("email_id", 1), ("email_id", 2)]]:
        assert (await panel.get(MESSAGE_URL, params=query)).status_code == 422
