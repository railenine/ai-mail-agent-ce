"""Exercise lazy reader API using real IMAP FETCH parsers on a fake wire."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aioimaplib
import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from src.api import workspace, workspace_reader
from src.api.security import protect_panel
from src.mail import live_attachments
from src.mail.archive_attachments import MAX_MIME_LINES
from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient
from test_imap_receipt_paging import _finish, _session

DETAIL = "/folders/messages"
BODY = "/folders/message-body"
AUTH = ("fixture", "synthetic-panel-password")
HEADER = "X-Mail-Body-Binding"
ROOT_ID = "<root@example.test>"
REPLY_ID = "<reply@example.test>"
ROOT_PATH = "Папка"
ROOT_WIRE = b"&BB8EMAQ,BDoEMA-"


def _mail(subject, ident, day, body, *, parent=None, attachment=False):
    lines = [
        f"From: {ident[1:-1]}", "To: Reader <reader@example.test>", "Cc: copy@example.test",
        "Bcc: blind@example.test", f"Subject: {subject}", f"Message-ID: {ident}",
        f"Date: {day} Jan 2026 10:00:00 +0000",
    ]
    if parent:
        lines.extend((f"References: {parent}", f"In-Reply-To: {parent}"))
    if not attachment:
        lines.append("Content-Type: text/html; charset=utf-8")
        return ("\r\n".join(lines) + f"\r\n\r\n<p>{body}</p>").encode()
    lines.extend([
        'Content-Type: multipart/mixed; boundary="fixture-boundary"',
        "MIME-Version: 1.0", "", "--fixture-boundary", "Content-Type: text/html; charset=utf-8", "",
        f"<p>{body}</p>", "--fixture-boundary", "Content-Type: text/csv",
        'Content-Disposition: attachment; filename="report.csv"', "", "one,two", "--fixture-boundary--", "",
    ])
    return "\r\n".join(lines).encode()


@pytest.fixture
def reader_service(monkeypatch):
    rows = {
        "INBOX": {7: _mail("Re: Revised topic", REPLY_ID, 3, "Reply body", parent=ROOT_ID)},
        ROOT_PATH: {7: _mail("Original topic", ROOT_ID, 1, "Opening body", attachment=True)},
        "Alias": {},
    }
    folders = [
        MailboxFolder("INBOX", "/", True, wire_name=b"INBOX"),
        MailboxFolder(ROOT_PATH, "/", True, wire_name=ROOT_WIRE),
        MailboxFolder("Alias", "/", True, wire_name=b"Alias"),
    ]
    state = SimpleNamespace(
        commands=[], rows=rows, folders=folders, epochs={"INBOX": 81, ROOT_PATH: 82, "Alias": 83},
        incomplete_header=False, announce_epoch_change=False, partial=False, connections=0,
        first_peek_wait=False, peek_started=asyncio.Event(), fallback_delay=0, disconnects=[],
        header_epoch_path=None, header_epoch_rows=[b"* OK [UIDVALIDITY 94] changed during header fetch\r\n"],
        wrong_header_uid=False, extra_list_rows=[], change_epoch_on_reopen=None,
        notice_after_search_path=None, duplicate_examine_uidvalidity=False,
    )

    class WireClient(IMAPClient):
        async def connect(self, *, select_mailbox):
            assert not select_mailbox
            state.connections += 1
            self.connection_number = state.connections
            if self.connection_number == 2 and state.fallback_delay:
                await asyncio.sleep(state.fallback_delay)
            self.path = None
            session, _ = _session(self._respond)
            self.client = session.client
            self._connection_lost = session._connection_lost
            self.client.protocol.state = aioimaplib.AUTH

        async def disconnect(self, *, logout=True):
            state.disconnects.append((self.connection_number, logout))
            self.client = None

        def _respond(self, command, tag):
            if command.startswith(b"EXAMINE "):
                quoted_name = command.removeprefix(b"EXAMINE ").decode()
                path = next(f.path for f in folders if f.quoted_name() == quoted_name)
                self.path = path
                if state.change_epoch_on_reopen == path and ("examine", path) in state.commands:
                    state.epochs[path] += 1
                state.commands.append(("examine", path))
                extra = b"* OK [UIDVALIDITY 94] Conflicting epoch\r\n" if state.duplicate_examine_uidvalidity else b""
                return (
                    f"* {len(rows[path])} EXISTS\r\n* OK [UIDVALIDITY {state.epochs[path]}] UIDs\r\n".encode()
                    + extra + tag + b" OK [READ-ONLY] EXAMINE complete\r\n"
                )
            assert command.startswith(b"UID FETCH ")
            _, _, uid_set, attrs = command.decode().split(" ", 3)
            return self._uid(tag, uid_set, attrs)

        async def list_folders(self):
            state.commands.append(("list",))
            return folders

        async def discover_move_folders(self):
            state.commands.append(("move_discover",))
            return True, folders

        async def _list_folder_rows(self, *, special_use=False):
            state.commands.append(("list",))
            return [b'() "/" "' + folder.wire_name + b'"' for folder in folders] + state.extra_list_rows

        async def _discover_move_folder_rows(self):
            return True, await self._list_folder_rows()

        async def find_thread_headers(self, identifiers):
            state.commands.append(("search", self.path))
            if self.path == state.notice_after_search_path and ("headers", self.path, "7") in state.commands:
                self.client.protocol.data_received(b"* OK [UIDVALIDITY 94] Changed after FETCH\r\n")
            if self.path == ROOT_PATH and 7 in rows[ROOT_PATH] and ROOT_ID in identifiers:
                return [FolderHeader(7, "Original topic", "root@example.test", None, False, ROOT_ID, (ROOT_ID,))], False
            return [], state.partial

        async def _candidate_headers(self, *args):
            return [], False

        def _uid(self, tag, uid_set, attrs):
            if attrs == "(UID RFC822.SIZE BODYSTRUCTURE)":
                state.commands.append(("structure", self.path, uid_set))
                part = (b'* 1 FETCH (UID 7 RFC822.SIZE 500 BODYSTRUCTURE '
                        b'("TEXT" "CSV" NIL NIL NIL "BASE64" 20 1 NIL ("ATTACHMENT" ("FILENAME" "report.csv"))))\r\n')
                return _finish(tag, part if self.path == ROOT_PATH else b"")
            assert "BODY.PEEK[" in attrs
            is_header = "HEADER.FIELDS" in attrs
            kind = "headers" if is_header else "body"
            state.commands.append((kind, self.path, uid_set))
            if not is_header and self.connection_number == 1 and state.first_peek_wait:
                state.peek_started.set()
                return None
            lines = []
            for uid in map(int, uid_set.split(",")):
                if (raw := rows[self.path].get(uid)) is None:
                    continue
                attributes = f'{uid} FETCH (FLAGS (\\Seen) INTERNALDATE "12-Jan-2026 12:00:00 +0000"'
                # Keep UID after the literal to exercise trailing attributes.
                if is_header:
                    if self.path == state.header_epoch_path:
                        lines.extend(state.header_epoch_rows)
                    field_names = attrs.partition("HEADER.FIELDS (")[2].partition(")")[0]
                    fields = set(field_names.encode().split())
                    raw_headers = raw.split(b"\r\n\r\n", 1)[0].split(b"\r\n")
                    raw = b"".join(line + b"\r\n" for line in raw_headers if line.split(b":")[0].upper() in fields)
                    if not state.incomplete_header:
                        raw += b"\r\n"
                    section = f"BODY[HEADER.FIELDS ({field_names})]<0>"
                else:
                    if state.announce_epoch_change:
                        lines.append(b"* OK [UIDVALIDITY 94] changed during body fetch\r\n")
                    size = len(raw)
                    if self.path == ROOT_PATH and getattr(state, "short_preview", False):
                        raw = raw.split(b"Content-Type: text/csv")[0]
                    attributes += f" RFC822.SIZE {size}"
                    section = "BODY[]<0>"
                lines.extend([
                    f"* {attributes} {section} {{{len(raw)}}}\r\n".encode(), raw,
                    f" UID {uid + (is_header and state.wrong_header_uid)})\r\n".encode(),
                ])
            return _finish(tag, b"".join(lines))

    for key, value in {
        "imap_enabled": True, "imap_move_enabled": True, "mail_sync_on_start": False,
        "imap_host": "fixtures.example.test", "imap_user": "fixture@example.test",
        "secret_key": "synthetic-key-for-lazy-reader-tests-32",
        "app_auth_enabled": True, "app_auth_username": AUTH[0], "app_auth_password": SecretStr(AUTH[1]),
    }.items():
        monkeypatch.setattr(workspace.settings, key, value)
    monkeypatch.setattr(workspace, "IMAPClient", WireClient)
    db = AsyncMock()
    db.execute.return_value = [(75, ROOT_PATH, 82, 7), (75, "Alias", 83, 99)]
    app = FastAPI()
    app.middleware("http")(protect_panel)
    app.include_router(workspace.router)
    app.dependency_overrides[workspace.get_db] = lambda: db
    return app, state


async def _get(app, path, *, authenticated=True, **kwargs):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost", auth=AUTH if authenticated else None,
    ) as client:
        return await client.get(path, **kwargs)


async def _detail(app, *, lazy=True, live_only=True):
    params = {"path": "INBOX", "uid_validity": 81, "uids": "7", "live_only": str(live_only)}
    if lazy:
        params["layout"] = "lazy"
    response = await _get(app, DETAIL, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_eager_reader_uses_structure_when_attachment_is_beyond_preview(reader_service):
    app, state = reader_service
    state.short_preview = True
    eager = await _detail(app, lazy=False)
    first, opening = eager["messages"]
    assert not first["has_attachments"]
    assert opening["truncated"] and not opening["attachments"] and opening["has_attachments"]
    assert [cmd for cmd in state.commands if cmd[0] == "structure"] == [("structure", ROOT_PATH, "7")]


async def test_lazy_keeps_eager_members_order_title_and_access_gates(reader_service, monkeypatch):
    # Both reads should see the same attachment clock when comparing their complete payloads.
    server_time = live_attachments.attachment_server_time()
    monkeypatch.setattr(live_attachments, "attachment_server_time", lambda: server_time)
    app, state = reader_service
    eager = await _detail(app, lazy=False)
    assert [item["folder"] for item in eager["messages"]] == ["INBOX", ROOT_PATH]
    assert eager["thread_subject"] == "Original topic"
    assert all(item["body_text"] and item["body_binding"] is None for item in eager["messages"])
    state.commands.clear()

    lazy = await _detail(app)
    assert lazy["thread_subject"] == eager["thread_subject"]
    assert lazy["partial"] == eager["partial"]
    assert [cmd for cmd in state.commands if cmd[0] == "body"] == [("body", "INBOX", "7")]
    assert ("headers", ROOT_PATH, "7") in state.commands
    first, pending = lazy["messages"]
    assert pending["has_attachments"] is True and first["has_attachments"] is False
    assert first.pop("body_context") != pending["body_context"]
    eager["messages"][0].pop("body_context")
    def read_location(item):
        binding = item.pop("read_binding")
        return workspace_reader.read_body_selector(binding, workspace_reader.read_flag_key()).location

    assert read_location(first) == read_location(eager["messages"][0])
    assert first == eager["messages"][0]
    eager_opening = eager["messages"][1]
    for field in ("uid", "folder", "subject", "to", "cc", "sent_at", "received_at", "unread", "move_anchor", "mailbox_locations"):
        assert pending[field] == eager_opening[field]
    assert pending["mailbox_locations"][0] == {"folder": ROOT_PATH, "uid_validity": 82, "uid": 7}
    assert pending["image_email_id"] == 75
    assert not pending["body_text"] and not pending["formatted"] and not pending["live_attachments"]

    state.commands.clear()
    hydrated = await _get(app, BODY, headers={HEADER: pending["body_binding"]})
    assert hydrated.status_code == 200
    assert "no-store" in hydrated.headers["Cache-Control"]
    expanded = hydrated.json()
    assert expanded["has_attachments"] is True
    assert expanded["attachments"] == ["report.csv"]
    assert expanded["live_attachments"][0]["filename"] == "report.csv"
    assert expanded.pop("body_context") == pending["body_context"]
    eager_opening.pop("body_context")
    # The content version and gated metadata are stable; the download token
    # and server timestamp may rotate between detail and explicit expansion.
    for field in ("live_attachments", "attachment_expires_at", "attachment_server_time"):
        expanded.pop(field)
        eager_opening.pop(field)
    assert read_location(expanded) == read_location(eager_opening)
    assert expanded == eager_opening
    assert [cmd for cmd in state.commands if cmd[0] == "body"] == [("body", ROOT_PATH, "7")]
    assert not any(cmd[0] == "search" for cmd in state.commands)


async def test_selector_rejects_unauthenticated_tampered_query_and_other_account(reader_service, monkeypatch):
    app, state = reader_service
    binding = (await _detail(app))["messages"][1]["body_binding"]
    state.commands.clear()
    assert (await _get(app, BODY, authenticated=False, headers={HEADER: binding})).status_code == 401
    assert (await _get(app, BODY, params={"binding": binding})).status_code == 404
    tampered = ("A" if binding[0] != "A" else "B") + binding[1:]
    assert (await _get(app, BODY, headers={HEADER: tampered})).status_code == 404
    monkeypatch.setattr(workspace.settings, "imap_user", "different-account@example.test")
    assert (await _get(app, BODY, headers={HEADER: binding})).status_code == 404
    assert not state.commands


async def test_selector_expires_without_opening_imap(reader_service, monkeypatch):
    app, state = reader_service
    monkeypatch.setattr(workspace_reader.time, "time", lambda: 1_600_000_000)
    binding = (await _detail(app))["messages"][1]["body_binding"]
    state.commands.clear()
    monkeypatch.setattr(workspace_reader.time, "time", lambda: 1_600_004_000)
    assert (await _get(app, BODY, headers={HEADER: binding})).status_code == 404
    assert not state.commands


@pytest.mark.parametrize("changed", ["epoch", "moved", "epoch-during-fetch"])
async def test_card_does_not_follow_replacement_even_with_archive_alias(reader_service, changed):
    app, state = reader_service
    binding = (await _detail(app, live_only=False))["messages"][1]["body_binding"]
    state.commands.clear()
    if changed == "epoch":
        state.epochs[ROOT_PATH] += 1
    elif changed == "moved":
        state.rows["Alias"][99] = state.rows[ROOT_PATH].pop(7)
    else:
        state.announce_epoch_change = True
    rejected = await _get(app, BODY, headers={HEADER: binding})
    assert rejected.status_code == (409 if changed == "epoch" else 404)
    expected = [("examine", ROOT_PATH)]
    if changed == "epoch-during-fetch":
        expected.append(("body", ROOT_PATH, "7"))
    assert state.commands == expected


async def test_incomplete_header_explicitly_falls_back_to_eager(reader_service):
    app, state = reader_service
    state.incomplete_header = True
    detail = await _detail(app)
    assert state.connections == 2
    assert [msg["body_text"] for msg in detail["messages"]] == ["Reply body", "Opening body"]
    assert all(msg["body_binding"] is None for msg in detail["messages"])


async def test_partial_discovery_retains_known_cards_without_first_body_read(reader_service):
    app, state = reader_service
    state.partial = True
    eager = await _detail(app, lazy=False)
    state.commands.clear()
    lazy = await _detail(app)
    assert eager["partial"] == lazy["partial"] is True
    assert eager["thread_subject"] == lazy["thread_subject"]
    assert [msg["folder"] for msg in eager["messages"]] == [msg["folder"] for msg in lazy["messages"]]
    assert all(msg["body_binding"] for msg in lazy["messages"])
    assert not any(cmd[0] == "body" for cmd in state.commands)


async def test_optional_first_peek_timeout_retries_from_original_scope_on_fresh_session(reader_service, monkeypatch):
    app, state = reader_service
    state.first_peek_wait = True
    monkeypatch.setattr(workspace, "_FIRST_READER_PEEK_SECONDS", 0.01)
    detail = await _detail(app)
    assert state.peek_started.is_set()
    assert state.connections == 2
    assert [cmd for cmd in state.commands if cmd[0] == "body"] == [
        ("body", "INBOX", "7"), ("body", "INBOX", "7"), ("body", ROOT_PATH, "7"),
    ]
    assert [msg["body_text"] for msg in detail["messages"]] == ["Reply body", "Opening body"]
    assert all(msg["body_binding"] is None for msg in detail["messages"])


async def test_optional_timeout_fallback_only_gets_remaining_request_time(reader_service, monkeypatch):
    app, state = reader_service
    state.first_peek_wait = True
    state.fallback_delay = 0.35
    monkeypatch.setattr(workspace, "_FIRST_READER_PEEK_SECONDS", 0.25)
    monkeypatch.setattr(workspace, "_LAZY_READER_TIMEOUT_SECONDS", 0.5)
    params = {"path": "INBOX", "uid_validity": 81, "uids": "7", "layout": "lazy"}
    response = await _get(app, DETAIL, params=params)
    assert response.status_code == 503
    assert state.connections == 2
    assert state.disconnects[-1] == (2, False)
    assert [cmd for cmd in state.commands if cmd[0] == "body"] == [("body", "INBOX", "7")]


async def test_external_cancellation_propagates_without_eager_fallback(reader_service, monkeypatch):
    app, state = reader_service
    state.first_peek_wait = True
    monkeypatch.setattr(workspace, "_FIRST_READER_PEEK_SECONDS", 10)
    read = asyncio.create_task(_detail(app))
    await asyncio.wait_for(state.peek_started.wait(), 2)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert state.connections == 1


async def test_verified_unpresentable_body_is_terminal_and_eager_marks_missing_member(reader_service):
    app, state = reader_service
    # Still below the preview byte cap, but beyond the existing MIME line cap.
    state.rows[ROOT_PATH][7] += b"\n" * (MAX_MIME_LINES + 1)
    lazy = await _detail(app, live_only=False)
    assert len(lazy["messages"]) == 2  # Header-only discovery cannot know the MIME line count.
    pending = lazy["messages"][1]
    state.commands.clear()

    response = await _get(app, BODY, headers={HEADER: pending["body_binding"]})
    assert response.status_code == 422
    assert "representation" in response.json()["detail"]
    assert state.commands == [("examine", ROOT_PATH), ("body", ROOT_PATH, "7")]

    # Eager discovery has actually attempted to present the opening body and
    # must not claim completeness after omitting it.
    eager = await _detail(app, lazy=False, live_only=False)
    assert eager["partial"]
    assert [msg["folder"] for msg in eager["messages"]] == ["INBOX"]


async def test_missing_requested_uid_falls_back_without_claiming_completeness(reader_service):
    app, state = reader_service
    response = await _get(app, DETAIL, params={
        "path": "INBOX", "uid_validity": 81, "uids": "7,8", "layout": "lazy",
    })
    assert response.status_code == 200
    assert state.connections == 2
    data = response.json()
    assert data["partial"]
    assert [message["folder"] for message in data["messages"]] == ["INBOX", ROOT_PATH]
    assert all(message["body_binding"] is None for message in data["messages"])


def _history_params(**kwargs):
    return {"path": "INBOX", "uid_validity": 81, "uids": "7", "layout": "history", **kwargs}


@pytest.mark.parametrize("live_only", [False, True])
async def test_history_is_live_headers_and_exact_aliases_only(reader_service, monkeypatch, live_only):
    app, state = reader_service
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", True)
    archive = AsyncMock(side_effect=AssertionError("History cannot read archived bodies"))
    monkeypatch.setattr(workspace, "_read_archived_folder_messages", archive)
    assert (await _get(app, DETAIL, params=_history_params(), authenticated=False)).status_code == 401
    assert not state.commands

    response = await _get(app, DETAIL, params=_history_params(live_only=str(live_only).lower()))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    data = response.json()
    assert not data["partial"] and data["thread_subject"] == "Original topic"
    assert state.commands == [
        ("list",), ("examine", "INBOX"), ("headers", "INBOX", "7"), ("structure", "INBOX", "7"), ("search", "INBOX"),
        ("examine", "Alias"),
        ("examine", ROOT_PATH), ("search", ROOT_PATH), ("headers", ROOT_PATH, "7"),
        ("structure", ROOT_PATH, "7"), ("search", ROOT_PATH),
    ]
    first, opening = data["messages"]
    assert [first["subject"], opening["subject"]] == ["Re: Revised topic", "Original topic"]
    assert opening["to"] == ["Reader <reader@example.test>"]
    assert opening["cc"] == ["copy@example.test"]
    assert opening["image_email_id"] == 75
    assert opening["mailbox_locations"] == [
        {"folder": ROOT_PATH, "uid_validity": 82, "uid": 7}, {"folder": "Alias", "uid_validity": 83, "uid": 99},
    ]
    assert first["body_context"] != opening["body_context"]
    for item in data["messages"]:
        assert item["body_binding"] and item["body_context"]
        assert (item["move_anchor"] is not None) is live_only
        assert item["body_text"] == "" and item["formatted"] is None and not item["truncated"]
        assert not item["attachments"] and not item["live_attachments"] and not item["attachment_downloads"]
        assert not item["manifest_binding"] and not item["pdf_previews"]
    archive.assert_not_awaited()

    state.commands.clear()
    body = await _get(app, BODY, headers={HEADER: opening["body_binding"]})
    assert body.status_code == 200
    assert body.json()["body_text"] == "Opening body"
    assert [cmd for cmd in state.commands if cmd[0] == "body"] == [("body", ROOT_PATH, "7")]
    assert not any(cmd[0] == "search" for cmd in state.commands)


@pytest.mark.parametrize("case,status", [
    ("incomplete", 503), ("wrong-uid", 503), ("ambiguous-wire", 503), ("ambiguous-examine", 503), ("empty", 404),
])
async def test_history_failure_never_falls_back_or_reads_body(reader_service, case, status):
    app, state = reader_service
    if case == "incomplete":
        state.incomplete_header = True
    elif case == "wrong-uid":
        state.wrong_header_uid = True
    elif case == "ambiguous-wire":
        state.extra_list_rows.append(b'() "/" "inbox"')
    elif case == "ambiguous-examine":
        state.duplicate_examine_uidvalidity = True
    else:
        state.rows["INBOX"].clear()

    response = await _get(app, DETAIL, params=_history_params())
    assert response.status_code == status
    assert state.connections == 1
    assert not any(cmd[0] == "body" for cmd in state.commands)
    assert "messages" not in response.json()


@pytest.mark.parametrize("case,code", [
    ("initial-source", "source_epoch_changed"),
    ("reopened-source", "source_epoch_changed"),
    ("reopened-neighbor", "history_epoch_changed"),
    ("fetch-source", "source_epoch_changed"),
    ("fetch-neighbor", "history_epoch_changed"),
    ("late-neighbor", "history_epoch_changed"),
])
async def test_history_reports_only_the_conflicting_folder_scope(reader_service, case, code):
    app, state = reader_service
    if case == "initial-source":
        state.epochs["INBOX"] += 1
    elif case.startswith("reopened-"):
        state.rows[ROOT_PATH].clear()  # A missing root triggers title-only EXAMINE.
        state.change_epoch_on_reopen = "INBOX" if case == "reopened-source" else "Alias"
    elif case == "late-neighbor":
        state.notice_after_search_path = ROOT_PATH
    else:
        state.header_epoch_path = "INBOX" if case == "fetch-source" else ROOT_PATH

    response = await _get(app, DETAIL, params=_history_params())
    assert response.status_code == 409
    assert response.json() == {"detail": {"code": code}}
    assert state.connections == 1
    assert not any(cmd[0] == "body" for cmd in state.commands)
    if case.startswith("reopened-"):
        assert state.commands.count(("examine", state.change_epoch_on_reopen)) == 2


@pytest.mark.parametrize("notices", [
    [b"* OK [UIDNOTSTICKY] No exact epoch\r\n"],
    [b"* OK [UIDVALIDITY 81] Same epoch\r\n"],
    [b"* OK [UIDVALIDITY 0] Invalid epoch\r\n"],
    [b"* OK [UIDVALIDITY 94] First epoch\r\n", b"* OK [UIDVALIDITY 95] Conflicting epoch\r\n"],
])
async def test_history_does_not_attribute_ambiguous_epoch_signal_to_source(reader_service, notices):
    app, state = reader_service
    state.header_epoch_path = "INBOX"
    state.header_epoch_rows = notices
    response = await _get(app, DETAIL, params=_history_params())
    assert response.status_code == 503
    assert response.json() == {"detail": "IMAP thread headers are unavailable"}
    assert state.connections == 1
    assert not any(cmd[0] == "body" for cmd in state.commands)


@pytest.mark.parametrize("layout", ["eager", "lazy"])
async def test_legacy_detail_keeps_unstructured_stale_epoch_error(reader_service, layout):
    app, state = reader_service
    state.epochs["INBOX"] += 1
    response = await _get(app, DETAIL, params=_history_params(layout=layout))
    assert response.status_code == 409
    assert response.json() == {"detail": "IMAP folder changed; reload the folder"}


async def test_partial_history_keeps_pending_cards_without_any_peek(reader_service):
    app, state = reader_service
    state.partial = True
    response = await _get(app, DETAIL, params=_history_params())
    assert response.status_code == 200
    data = response.json()
    assert data["partial"] and len(data["messages"]) == 2
    assert all(msg["body_binding"] and not msg["body_text"] for msg in data["messages"])
    assert state.connections == 1
    assert not any(cmd[0] == "body" for cmd in state.commands)
