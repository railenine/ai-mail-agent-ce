import asyncio
import base64
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.models import Email
from src.db.archive_models import EmailMailbox
from src.mail.folders import MailboxFolder, parse_folders
from src.mail.imap_client import IMAPClient
from src.mail.folder_browse import FolderHeader, group_headers
from src.mail.thread_browse import load_thread
from unittest.mock import AsyncMock
from src.main import app


def test_parse_imap_folder_names_and_hierarchy():
    name = base64.b64encode("Клиенты".encode("utf-16-be")).rstrip(b"=").replace(b"/", b",")
    folders = parse_folders([
        b'LIST (\\Noselect) "/" "' + "Проекты".encode() + b'"',
        b'LIST () "/" "' + "Проекты".encode() + b'/2026"',
        b'LIST () "." "Work.&' + name + b'-"',
        rb'LIST () "/" "R&-D \"Notes\""',
        rb'LIST () NIL INBOX',
        rb'LIST () NIL {11}', b"Team Folder",
        b"unrelated server response",
    ])
    assert folders[0] == MailboxFolder("INBOX", None, True)
    assert set(folders[1:]) == {
        MailboxFolder("Проекты", "/", False),
        MailboxFolder("Проекты/2026", "/", True),
        MailboxFolder("Work.Клиенты", ".", True),
        MailboxFolder('R&D "Notes"', "/", True),
        MailboxFolder("Team Folder", None, True),
    }


def test_special_folders_use_imap_flags_or_known_names():
    folders = parse_folders([
        rb'LIST (\Sent) "/" "Outgoing"',
        rb'LIST () "/" "Team/Drafts"',
        rb'LIST () NIL "Trash"',
    ])
    assert {folder.path: folder.kind for folder in folders} == {
        "Outgoing": "sent", "Team/Drafts": "drafts", "Trash": "trash",
    }


@pytest.mark.asyncio
async def test_common_logistics_ancestor_does_not_mix_cargo_in_list_or_reader():
    subjects = ["Грузы 123+456", "Счета к оплате: грузы 456 + 123", "Груз 1234"]
    headers = [FolderHeader(i, subject, "sender", None, False, f"<{i}>", ("<root>", f"<{i}>"))
               for i, subject in enumerate(subjects, 1)]
    folder = MailboxFolder("INBOX/Перемещения", "/", True)
    assert [[h.uid for h in g] for g in group_headers(headers, by_cargo=folder.by_cargo)] == [[3], [1, 2]]
    assert len(group_headers(headers)) == 1
    client = AsyncMock()
    client.find_thread_headers.return_value = headers, False
    client.movement_headers.return_value = headers, False

    async def bodies(ids):
        return [dict(uid=h.uid, message_id=h.message_id, identifiers=h.identifiers, subject=h.subject,
                     sent_at=None, received_at=None) for h in headers if h.uid in ids]

    client.browse_folder_messages.side_effect = bodies
    messages, partial = await load_thread(client, folder, [folder], {1})
    assert not partial and [m["uid"] for m in messages] == [2, 1]


@pytest.mark.asyncio
async def test_opening_any_message_shows_the_whole_chain_across_folders():
    """A message filed in one folder must still reveal replies living elsewhere."""
    inbox = MailboxFolder("INBOX", "/", True)
    seminars = MailboxFolder("INBOX/Семинары", "/", True)
    other = MailboxFolder("INBOX/Прочее", "/", True)
    chain = [
        (1, "INBOX/Семинары", "тема", "<root>", ("<root>",)),
        (2, "INBOX", "Re: тема", "<reply>", ("<root>", "<reply>")),
        (3, "INBOX/Прочее", "Re: Re: тема", "<last>", ("<reply>", "<last>")),
    ]
    folders = {seminars.path: seminars, inbox.path: inbox, other.path: other}
    client = AsyncMock()

    async def bodies(ids):
        return [dict(uid=uid, message_id=mid, identifiers=ids_, subject=subject, sender="a@test",
                     sent_at=None, received_at=None)
                for uid, path, subject, mid, ids_ in chain if uid in ids]

    async def headers(anchors):
        found = [FolderHeader(uid, subject, "a@test", None, False, mid, ids_)
                 for uid, path, subject, mid, ids_ in chain
                 if set(anchors).intersection(ids_) and folders[path].path == client.selected]
        return found, False

    client.browse_folder_messages.side_effect = bodies
    client.sender_headers.return_value = ([], False)
    client.find_thread_headers.side_effect = headers
    client.examine_folder.return_value = (1, 1)
    client.selected = seminars.path

    async def examine(folder):
        client.selected = folder.path
        return 1, 1

    client.examine_folder.side_effect = examine
    messages, partial = await load_thread(client, seminars, list(folders.values()), {1})
    assert not partial and {m["message_id"] for m in messages} == {"<root>", "<reply>", "<last>"}


@pytest.mark.asyncio
async def test_independent_mail_with_same_topic_and_sender_joins_across_folders():
    inbox = MailboxFolder("INBOX", "/", True)
    seminars = MailboxFolder("INBOX/Семинары", "/", True)
    mail = {
        "INBOX/Семинары": (1, "Тест imap", "<a>"),
        "INBOX": (7, "Re: тест  IMAP", "<b>"),
    }
    client = AsyncMock()
    client.selected = seminars.path

    async def examine(folder):
        client.selected = folder.path
        return 1, 1

    async def bodies(ids):
        return [dict(uid=uid, message_id=mid, identifiers=(mid,), subject=subject, sender="Olya <o@test>",
                     sent_at=None, received_at=None)
                for uid, subject, mid in mail.values() if uid in ids]

    async def senders(addresses):
        uid, subject, mid = mail[client.selected]
        return [FolderHeader(uid, subject, "o@test", None, False, mid, (mid,))], False

    client.examine_folder.side_effect = examine
    client.browse_folder_messages.side_effect = bodies
    client.sender_headers.side_effect = senders
    client.find_thread_headers.return_value = ([], False)
    messages, partial = await load_thread(client, seminars, [seminars, inbox], {1})
    assert not partial
    assert {(m["folder"], m["uid"]) for m in messages} == {("INBOX/Семинары", 1), ("INBOX", 7)}


def test_independent_messages_with_same_subject_and_sender_join():
    subjects = ["тест imap на сервере", "Re: Тест  IMAP на сервере", "тест imap на сервере",
                "тест imap на сервере 2", "", ""]
    headers = [FolderHeader(i, s, "Other <b@test>" if i == 2 else "Sender <a@test>", None, False,
                            f"<{i}>", (f"<{i}>",)) for i, s in enumerate(subjects)]
    assert {tuple(h.uid for h in g) for g in group_headers(headers)} == {(0, 1), (2,), (3,), (4,), (5,)}


def test_topic_grouping_recovers_messages_with_reply_headers_and_spacing():
    headers = [
        FolderHeader(1, "Обновление ( смена) расписания учебного семинара", "Demo <speaker@example.test>", None, False,
                     "<a>", ("<a>",)),
        FolderHeader(2, "Re: Обновление ( смена) расписания учебного семинара", "Demo <speaker@example.test>", None, False,
                     "<b>", ("<a>", "<b>")),
        FolderHeader(3, "Fwd: Обновление (смена) расписания учебного семинара", "Demo <speaker@example.test>", None, False,
                     "<c>", ("<c>",)),
    ]
    assert {tuple(item.uid for item in group) for group in group_headers(headers)} == {(1, 2, 3)}


def test_movements_resolve_nov_alias_only_when_unambiguous():
    subjects = ["Груз №90001", "Re: NOV 69, груз 90001", "nov-69", "NOV 690", "NOV 6.9"]
    def groups(names):
        headers = [FolderHeader(i, s, "", None, False, None, ()) for i, s in enumerate(names)]
        return {tuple(h.uid for h in g) for g in group_headers(headers, by_cargo=True)}
    assert groups(subjects) == {(0, 1, 2), (3,), (4,)}
    assert groups(subjects + ["NOV 69: груз 90002"]) == {(0, 1), (2,), (3,), (4,), (5,)}


@pytest_asyncio.fixture
async def local_agent_data(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        async with sessions() as db:
            db.add_all([
                Email(message_id="<one@test.example>", subject="Estimate", sender="Anna", is_read=True),
                Email(message_id="<local-only@test.example>", subject="Estimate", sender="Maria"),
            ])
            await db.commit()
        yield
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_archive_search_finds_older_branch_and_opens_cross_folder_members(monkeypatch, local_agent_data):
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    title = "Обновление ( смена) расписания учебного семинара"
    messages = [
        ("Семинары", 1, title, "a@example.test", "<a@test>", ["<a@test>"]),
        ("INBOX", 1, "Re: " + title, "b@example.test", "<b@test>", ["<a@test>", "<b@test>"]),
        ("материалы", 1, "Fwd: Обновление (смена) расписания учебного семинара", "a@example.test", "<c@test>", ["<c@test>"]),
    ]
    messages.extend(("Семинары", uid, f"Тема {uid}", "a@example.test", f"<{uid}@test>", []) for uid in range(2, 53))
    async for db in app.dependency_overrides[get_db]():
        now = datetime.now(UTC)
        for folder, uid, subject, sender, message_id, identifiers in messages:
            email = Email(message_id=message_id, subject=subject, sender=sender, imap_identifiers=identifiers)
            db.add(EmailMailbox(email=email, folder=folder, uid=uid, uid_validity=99, is_read=True, last_seen_at=now))
        await db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        listing = "/api/workspace/folders/threads"
        params = {"path": "Семинары"}
        first = (await client.get(listing, params=params)).json()
        assert first["has_more"] and all(branch["uids"] != [1] for branch in first["threads"])
        result = (await client.get(listing, params={**params, "q": title})).json()
        assert result["total"] == 1 and result["threads"][0]["message_count"] == 3
        opened = await client.get("/api/workspace/folders/messages", params={**params, "uids": "1", "uid_validity": 99})
        assert opened.status_code == 200
        assert {message["folder"] for message in opened.json()["messages"]} == {"Семинары", "INBOX", "материалы"}


@pytest.mark.asyncio
async def test_imap_catalog_and_read_only_folder_browsing(monkeypatch, local_agent_data):
    commands = []
    headers = [
        b"Message-ID: <one@test.example>\r\nSubject: Estimate\r\nFrom: Anna <a@test.example>\r\n\r\n",
        b"Message-ID: <two@test.example>\r\nIn-Reply-To: <one@test.example>\r\n"
        b"Subject: Re: Estimate\r\nFrom: Ivan <i@test.example>\r\n\r\n",
        b"Message-ID: <unrelated@test.example>\r\nSubject: Estimate\r\nFrom: Maria <m@test.example>\r\n\r\n",
    ]
    first_body = b"Message-ID: <one@test.example>\r\nFrom: Anna <a@test.example>\r\nSubject: Estimate\r\n\r\nFirst message.\r\n"
    second_body = (
        b"Message-ID: <two@test.example>\r\nIn-Reply-To: <one@test.example>\r\n"
        b"From: Ivan <i@test.example>\r\nSubject: Re: Estimate\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Second message.</p><blockquote><p>First message.</p></blockquote>"
        b"<script>Ignored</script><img src='https://example.test/pixel'>"
    )
    sent_reply = (
        b"Message-ID: <sent@test.example>\r\nReferences: <one@test.example> <two@test.example>\r\n"
        b"From: Me <me@test.example>\r\nSubject: Re: Estimate\r\n\r\nReply from Sent.\r\n"
    )
    sent_headers = [
        (400, sent_reply.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"), (401, headers[0]), (402, headers[2]),
    ]

    def fetch_line(seq, attrs, body, tail=b")"):
        return (str(seq).encode() + b" FETCH (" + attrs + b" {" + str(len(body)).encode() +
                b"}\r\n" + body + tail + b"\r\n")

    async def serve_imap(reader, writer):
        try:
            selected = None
            writer.write(b"* OK Test IMAP ready\r\n")
            await writer.drain()
            while line := await reader.readline():
                tag, _, request = line.strip().partition(b" ")
                verb = request.split(b" ", 1)[0].upper()
                command = verb if verb != b"UID" else b" ".join(request.split()[:2])
                commands.append(command)
                if verb == b"CAPABILITY":
                    writer.write(b"* CAPABILITY IMAP4rev1 IDLE\r\n")
                elif verb == b"LIST":
                    assert request == b'LIST "" "*"'
                    writer.write(
                        b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n'
                        b'* LIST (\\Sent) "/" "Sent"\r\n'
                        b'* LIST (\\Noselect) "/" "Work"\r\n'
                        b'* LIST () "/" {11}\r\nWork/Design\r\n'
                    )
                elif verb == b"STATUS":
                    assert b"(UNSEEN)" in request
                    unseen = b"2" if b"INBOX" in request else b"0"
                    writer.write(b"* STATUS " + request.removeprefix(b"STATUS ").split(b" ", 1)[0] + b" (UNSEEN " + unseen + b")\r\n")
                elif verb == b"EXAMINE":
                    selected = request.removeprefix(b"EXAMINE ")
                    assert selected in {b'"Work/Design"', b'"Sent"', b'"INBOX"'}
                    count = 0 if selected == b'"INBOX"' else 3
                    writer.write(f"* {count} EXISTS\r\n* OK [UIDVALIDITY 99] Stable UIDs\r\n".encode())
                elif verb == b"FETCH":
                    assert request.startswith(b"FETCH 1:3 (UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS")
                    fetched = sent_headers if selected == b'"Sent"' else list(enumerate(headers, start=200))
                    for index, (uid, raw) in enumerate(fetched, start=1):
                        flags = b"()" if index == 1 else b"(\\Seen)"
                        prefix = b'FLAGS ' + flags + b' INTERNALDATE "22-Nov-2026 09:00:00 +0300" BODY[HEADER.FIELDS (MESSAGE-ID)]<0>'
                        writer.write(b"* " + fetch_line(index, prefix, raw, f" UID {uid})".encode()))
                elif command == b"UID SEARCH":
                    if b'FROM "a@test.example"' in request:
                        writer.write(b"* SEARCH\r\n" + tag + b" OK Done\r\n")
                        await writer.drain()
                        continue
                    assert b'HEADER References "<one@test.example>"' in request
                    writer.write(b"* SEARCH 400 401 402\r\n" if selected == b'"Sent"' else b"* SEARCH\r\n")
                elif request == b"UID FETCH 200,201,202 (UID RFC822.SIZE BODYSTRUCTURE)":
                    writer.write(
                        b'* 1 FETCH (UID 200 RFC822.SIZE 500 BODYSTRUCTURE ("IMAGE" "PNG" NIL NIL NIL '
                        b'"BASE64" 20 NIL ("ATTACHMENT" ("FILENAME" "photo.png"))))\r\n'
                        b'* 3 FETCH (UID 202 RFC822.SIZE 500 BODYSTRUCTURE ("IMAGE" "PNG" NIL "<logo>" NIL '
                        b'"BASE64" 20 NIL ("INLINE" ("FILENAME" "logo.png"))))\r\n'
                    )
                elif command == b"UID FETCH" and b"HEADER.FIELDS" in request:
                    assert selected == b'"Sent"'
                    assert request.startswith(b"UID FETCH 402,401,400 ")
                    for seq, (uid, raw) in enumerate(sent_headers, start=1):
                        attrs = f"UID {uid} FLAGS (\\Seen) BODY[HEADER.FIELDS (MESSAGE-ID)]<0>".encode()
                        writer.write(b"* " + fetch_line(seq, attrs, raw))
                elif command == b"UID FETCH":
                    assert b"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]" in request
                    if selected == b'"Sent"':
                        assert request.startswith(b"UID FETCH 400 ")
                        payloads = [(1, 400, sent_reply)]
                        hour = 10
                    else:
                        assert request.startswith(b"UID FETCH 200,201 ")
                        payloads = [(1, 200, first_body), (2, 201, second_body)]
                        hour = 9
                    for seq, uid, body in payloads:
                        attrs = f'UID {uid} FLAGS (\\Seen) INTERNALDATE "22-Nov-2026 {hour:02}:00:00 +0300" RFC822.SIZE {len(body)} BODY[]<0>'.encode()
                        writer.write(b"* " + fetch_line(seq, attrs, body))
                elif verb == b"LOGOUT":
                    writer.write(b"* BYE Logging out\r\n")
                writer.write(tag + (b" OK [READ-ONLY] Done\r\n" if verb == b"EXAMINE" else b" OK Done\r\n"))
                await writer.drain()
                if verb == b"LOGOUT":
                    break
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve_imap, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr("src.api.workspace.IMAPClient", lambda *_: IMAPClient(
        "127.0.0.1", port, "test", "test", use_ssl=False,
    ))
    async with server, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost",
    ) as client:
        response = await asyncio.wait_for(client.get("/api/workspace/folders"), timeout=5)
        assert response.status_code == 200
        assert response.json() == {
            "enabled": True,
            "move_enabled": False,
            "folders": [
                {"path": "INBOX", "delimiter": "/", "selectable": True, "kind": "inbox", "unread_count": 2, "move_target": False},
                {"path": "Sent", "delimiter": "/", "selectable": True, "kind": "sent", "unread_count": 0, "move_target": False},
                {"path": "Work", "delimiter": "/", "selectable": False, "kind": "folder", "unread_count": 0, "move_target": False},
                {"path": "Work/Design", "delimiter": "/", "selectable": True, "kind": "folder", "unread_count": 0, "move_target": False},
            ],
        }
        catalog_commands = [b"CAPABILITY", b"LOGIN", b"LIST", b"STATUS", b"STATUS", b"STATUS"]
        assert commands == catalog_commands + [b"LOGOUT"]

        threads_url = "/api/workspace/folders/threads"
        messages_url = "/api/workspace/folders/messages"
        response = await client.get(threads_url, params={"path": "Work/Design"})
        assert response.status_code == 200
        data = response.json()
        assert data["uid_validity"] == 99 and data["total"] == data["scanned"] == 3
        assert data["has_more"] is False
        assert [item["uids"] for item in data["threads"]] == [[202], [200, 201]]
        assert data["threads"][0]["attachment_messages"] == []
        assert [m["uid"] for m in data["threads"][1]["attachment_messages"]] == [200]
        assert [(item["message_count"], item["message_count_partial"]) for item in data["threads"]] == [(1, False), (3, False)]
        assert commands[len(catalog_commands) + 1:] == [
            b"CAPABILITY", b"LOGIN", b"LIST", b"EXAMINE", b"FETCH", b"UID FETCH", b"EXAMINE",
            b"EXAMINE", b"FETCH", b"EXAMINE", b"EXAMINE", b"LOGOUT",
        ]
        assert data["threads"][1]["unread"]
        assert all("agent" not in thread for thread in data["threads"])

        params = {"path": "Work/Design", "uid_validity": 99, "uids": "201,200"}
        reply = await client.get(messages_url, params=params)
        assert reply.status_code == 200
        conversation = reply.json()
        messages = conversation["messages"]
        assert not conversation["partial"]
        assert [message["uid"] for message in messages] == [400, 201, 200]
        assert messages[0]["folder"] == "Sent"
        assert messages[0]["body_text"].strip() == "Reply from Sent."
        assert messages[1]["body_text"] == "Second message.\n> First message."
        assert '<details class="mail-quote">' in messages[1]["formatted"]["html"]
        assert "example.test/pixel" not in messages[1]["formatted"]["html"]
        assert 'src="https://example.test/pixel"' in messages[1]["formatted"]["html_with_media"]
        assert messages[2]["body_text"].strip() == "First message."
        assert not messages[1]["unread"]
        assert not messages[1]["truncated"]
        assert (await client.get(messages_url, params={**params, "uid_validity": 100})).status_code == 409
        assert (await client.get(threads_url, params={"path": "Work"})).status_code == 404
        assert (await client.get(messages_url, params={**params, "uids": "1:*"})).status_code == 422

        assert commands.count(b"STATUS") == 3
        assert commands.count(b"EXAMINE") >= 4
        assert commands.count(b"LOGOUT") >= 4

        monkeypatch.setattr(settings, "imap_enabled", False)
        before = list(commands)
        assert (await client.get("/api/workspace/folders")).json() == {
            "enabled": False, "move_enabled": False, "folders": [],
        }
        assert (await client.get(threads_url, params={"path": "Work/Design"})).status_code == 503
        assert commands == before
