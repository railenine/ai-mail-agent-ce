"""Opt-in representative body reads against a synthetic IMAP protocol transcript."""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aioimaplib
import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace, workspace_reader
from test_imap_receipt_paging import _FIELDS, _finish, _session


PATH = "Папка"
WIRE = b"&BB8EMAQ,BDoEMA-"
EXAMINE = b'EXAMINE "' + WIRE + b'"'
SELECTOR_FIELDS = {"read_binding", "representative_uid", "body_binding", "body_context"}
MAIL = {
    7: (b"Newer receipt", b"new@example.test", b"03-Nov-2026 12:00:00 +0000", b""),
    95: (b"Older receipt", b"old@example.test", b"01-Nov-2026 12:00:00 +0000",
         b"References: <7@example.test>\r\n"),
}


@pytest.fixture
def service(monkeypatch):
    for key, value in {
        "imap_enabled": True, "imap_move_enabled": True, "mail_sync_on_start": False,
        "imap_host": "fixture.example.test", "imap_user": "reader@example.test",
    }.items():
        monkeypatch.setattr(workspace.settings, key, value)
    state = SimpleNamespace(
        sessions=[], epoch=b"81", examine_extra=b"", epoch_prefix=b"OK ", tagged_fetch_code=b"",
        list_extra=b"", move_supported=True, missing_receipt_date=False, change_account_on_fetch=False,
        examine_followup=b"", header_notice=b"", body_notice=b"", notice_position="before_tag",
        literal_notice=b"", count_examine_followup=b"", count_examine_epoch=None,
    )

    def fetch_response(tag, payload, notice, *, tagged_code=b""):
        tagged = tag + b" OK " + tagged_code + b"done\r\n"
        if state.notice_position == "before_literal":
            return notice + payload + tagged
        if state.notice_position == "after_tag":
            return payload + tagged + notice
        return payload + notice + tagged

    def headers(uid):
        subject, sender, _, references = MAIL[uid]
        return (
            b"Subject: " + subject + b"\r\nFrom: " + sender + b"\r\n"
            + f"Message-ID: <{uid}@example.test>\r\n".encode() + references
            + b"Date: 1 Nov 2026 12:00:00 +0000\r\n"
        )

    def respond(command, tag):
        if command == b"CAPABILITY":
            features = b" MOVE UIDPLUS SPECIAL-USE" if state.move_supported else b""
            return _finish(tag, b"* CAPABILITY IMAP4rev1" + features + b"\r\n")
        if command.startswith(b'LIST "" "*"'):
            return _finish(tag, b'* LIST () "/" "' + WIRE + b'"\r\n' + state.list_extra)
        if command in {EXAMINE, b'EXAMINE "' + PATH.encode() + b'"'}:
            followup = state.examine_followup
            epoch = state.epoch
            if state.sessions[-1].count(command) > 1:
                followup += state.count_examine_followup
                epoch = state.count_examine_epoch if state.count_examine_epoch is not None else epoch
            return _finish(
                tag, b"* 2 EXISTS\r\n* " + state.epoch_prefix + b"[UIDVALIDITY " + epoch + b"] epoch\r\n"
                + state.examine_extra,
            ) + followup
        if command == b"UID SEARCH UNSEEN":
            return _finish(tag, b"* SEARCH " + b" ".join(str(u).encode() for u in state.unseen) + b"\r\n")
        if command.startswith(b"FETCH 1:2 "):
            assert b"BODY.PEEK[HEADER.FIELDS (" + _FIELDS + b")]" in command
            lines = []
            for seq, uid in enumerate(MAIL, 1):
                raw = headers(uid) + b"\r\n" + state.literal_notice
                date = b"" if state.missing_receipt_date else b' INTERNALDATE "' + MAIL[uid][2] + b'"'
                flags = b"" if uid in getattr(state, "unseen", MAIL) else b"\\Seen"
                lines.append(
                    f"* {seq} FETCH (UID {uid} FLAGS (".encode() + flags + b")" + date
                    + b" BODY[HEADER.FIELDS (" + _FIELDS + b")]<0> {"
                    + str(len(raw)).encode() + b"}\r\n" + raw + b")\r\n"
                )
            if state.change_account_on_fetch:
                monkeypatch.setattr(workspace.settings, "imap_user", "other@example.test")
            return fetch_response(tag, b"".join(lines), state.header_notice, tagged_code=state.tagged_fetch_code)
        if command.startswith(b"UID FETCH "):
            _, _, uid_text, attrs = command.split(b" ", 3)
            if attrs == b"(UID RFC822.SIZE BODYSTRUCTURE)":
                if getattr(state, "structure_status", None):
                    return tag + b" " + state.structure_status + b" structure unavailable\r\n"
                return _finish(tag, b"")
            assert b"BODY.PEEK[]<0." in attrs
            uid = int(uid_text)
            seq = list(MAIL).index(uid) + 1
            raw = headers(uid) + f"\r\nBody for UID {uid}\r\n".encode() + state.literal_notice
            size = len(raw)
            return fetch_response(
                tag, f'* {seq} FETCH (UID {uid} FLAGS () INTERNALDATE "'.encode() + MAIL[uid][2]
                + f'" RFC822.SIZE {size} BODY[]<0> {{{size}}}\r\n'.encode() + raw + b")\r\n",
                state.body_notice,
            )
        pytest.fail(f"Unexpected IMAP command: {command!r}")

    @asynccontextmanager
    async def imap_session(**kwargs):
        client, wire = _session(respond)
        client.client.protocol.state = aioimaplib.AUTH
        state.sessions.append(wire.commands)
        yield client

    monkeypatch.setattr(workspace, "imap_session", imap_session)
    db = AsyncMock()
    db.execute.return_value = []
    app = FastAPI()
    app.include_router(workspace.router)
    app.dependency_overrides[workspace.get_db] = lambda: db
    return app, state


async def get(app, route, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        return await client.get(route, **kwargs)


async def page(app, *, with_body=True, order="received", counts="deferred"):
    params = {"path": PATH, "order_mode": order}
    if counts:
        params["counts"] = counts
    if with_body:
        params["representative"] = "body"
    response = await get(app, "/folders/threads", params=params)
    assert response.status_code == 200, response.text
    return response


@pytest.mark.parametrize("reply", [b"NO", b"BAD"])
async def test_structure_failure_preserves_threads_and_reader(service, reply):
    app, state = service
    state.structure_status = reply
    row, = (await page(app)).json()["threads"]
    assert row["uids"] == [7, 95] and not row["attachment_messages"]
    assert row["body_binding"]


async def test_unread_filter_binds_older_unread_sibling_and_keeps_source_window(service):
    app, state = service
    state.unseen = [95]
    response = await get(app, "/folders/threads", params={
        "path": PATH, "unread_only": "true", "representative": "body", "counts": "deferred",
    })
    assert response.status_code == 200, response.text
    result = response.json()
    row, = result["threads"]
    assert row["uids"] == [7, 95]
    assert row["unread_uid"] == row["representative_uid"] == 95
    assert result["total"] == result["scanned"] == 1
    assert not result["has_more"]
    assert workspace_reader.read_body_selector(row["read_binding"], workspace_reader.read_flag_key()).uid == 95
    assert all(b"STORE" not in command for session in state.sessions for command in session)


@pytest.mark.parametrize("order,missing_date,expected_uid,fetches", [
    ("received", False, 7, 1),
    ("server", False, 95, 1),
    ("received", True, 95, 2),
])
async def test_opt_in_binds_the_visible_header_and_only_peeks_that_uid(service, order, missing_date, expected_uid, fetches):
    app, state = service
    state.missing_receipt_date = missing_date
    legacy = (await page(app, with_body=False, order=order)).json()
    selected = await page(app, order=order)
    payload = selected.json()
    row, = payload["threads"]
    assert SELECTOR_FIELDS.isdisjoint(legacy["threads"][0])
    assert payload == {**legacy, "threads": [{**legacy["threads"][0], **{k: row[k] for k in SELECTOR_FIELDS}}]}
    assert payload["account_key"]  # Existing manual MOVE response is unchanged.
    assert payload["order_mode"] == ("server" if missing_date else order)
    assert selected.headers["Cache-Control"] == "private, no-store"
    assert row["uids"] == [7, 95]
    assert row["representative_uid"] == expected_uid
    assert (row["subject"], row["sender"]) == tuple(value.decode() for value in MAIL[expected_uid][:2])
    assert state.sessions[1] == state.sessions[0]
    assert state.sessions[1].count(EXAMINE) == 1
    assert sum(cmd.startswith(b"FETCH 1:2 ") for cmd in state.sessions[1]) == fetches
    card = workspace_reader.read_body_selector(row["body_binding"], workspace_reader.reader_key())
    assert card.folder.path == PATH and card.folder.wire_name == WIRE
    assert (card.uid_validity, card.uid, card.move_allowed) == (81, expected_uid, False)

    body = await get(app, "/folders/message-body", headers={"X-Mail-Body-Binding": row["body_binding"]})
    assert body.status_code == 200, body.text
    message = body.json()
    assert message["uid"] == expected_uid and message["folder"] == PATH
    assert message["body_text"].strip() == f"Body for UID {expected_uid}"
    assert message["body_context"] == row["body_context"]
    assert message["move_anchor"] is None and message["unread"]
    examine, fetch = state.sessions[-1]
    assert examine == EXAMINE
    assert fetch.startswith(f"UID FETCH {expected_uid} (".encode()) and b" BODY.PEEK[]<0." in fetch


@pytest.mark.parametrize("change", [
    {"list_extra": b'* LIST () "/" "' + WIRE + b'"\r\n'},
    {"list_extra": b'* LIST () "/" "' + PATH.encode() + b'"\r\n'},
    {"epoch_prefix": b"OK prose containing "},
    {"epoch": b"4294967296"},
    {"examine_extra": b"* OK [UIDVALIDITY 82] conflicting epoch\r\n"},
    {"examine_extra": b"* OK [UIDNOTSTICKY] epoch is not persistent\r\n"},
    {"examine_extra": b"* 2 EXISTS\r\n"},
    {"tagged_fetch_code": b"[UIDVALIDITY 94] "},
])
async def test_ambiguous_metadata_keeps_legacy_rows_and_does_not_reexamine(service, change):
    app, state = service
    for key, value in change.items():
        setattr(state, key, value)
    legacy = (await page(app, with_body=False)).json()
    candidate = (await page(app)).json()
    assert candidate == legacy
    assert SELECTOR_FIELDS.isdisjoint(candidate["threads"][0])
    assert sum(cmd.startswith(b"EXAMINE ") for cmd in state.sessions[-1]) == 1


@pytest.mark.parametrize("move_enabled,move_supported", [(False, True), (True, False)])
async def test_verified_reader_does_not_require_move(service, monkeypatch, move_enabled, move_supported):
    app, state = service
    state.move_supported = move_supported
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", move_enabled)
    legacy = (await page(app, with_body=False, counts=None)).json()
    payload = (await page(app, counts=None)).json()
    assert "account_key" not in payload
    row, = payload["threads"]
    assert payload == {**legacy, "threads": [{**legacy["threads"][0], **{k: row[k] for k in SELECTOR_FIELDS}}]}
    # Full count enrichment may already re-examine; the opt-in does not add a command.
    assert state.sessions[-1] == state.sessions[-2]


async def test_selector_stops_before_peek_if_the_account_or_epoch_changed(service, monkeypatch):
    app, state = service
    row = (await page(app)).json()["threads"][0]
    headers = {"X-Mail-Body-Binding": row["body_binding"]}
    with monkeypatch.context() as env:
        env.setattr(workspace.settings, "imap_user", "other@example.test")
        assert (await get(app, "/folders/message-body", headers=headers)).status_code == 404
        assert len(state.sessions) == 1
    state.epoch = b"82"
    assert (await get(app, "/folders/message-body", headers=headers)).status_code == 409
    assert state.sessions[-1] == [EXAMINE]
    new_row = (await page(app)).json()["threads"][0]
    assert new_row["body_context"] != row["body_context"]


async def test_no_selector_if_account_changes_during_list(service):
    app, state = service
    state.change_account_on_fetch = True
    row = (await page(app)).json()["threads"][0]
    assert SELECTOR_FIELDS.isdisjoint(row)


@pytest.mark.parametrize("notice", [
    b"* OK [UIDVALIDITY 94] mailbox epoch changed\r\n",
    b"* NO [UIDNOTSTICKY] mailbox no longer has sticky UIDs\r\n",
])
@pytest.mark.parametrize("position", ["before_literal", "before_tag", "after_tag"])
async def test_unsolicited_epoch_notice_invalidates_list_and_body_reads(service, notice, position):
    app, state = service
    selected = (await page(app)).json()
    row, = selected["threads"]
    state.notice_position = position
    state.header_notice = notice
    previous = (await page(app, with_body=False)).json()
    assert (await page(app)).json() == previous
    assert SELECTOR_FIELDS.isdisjoint(previous["threads"][0])
    assert state.sessions[-1].count(EXAMINE) == 1

    state.body_notice = notice
    rejected = await get(app, "/folders/message-body", headers={"X-Mail-Body-Binding": row["body_binding"]})
    assert rejected.status_code == 404
    assert "Body for UID" not in rejected.text
    assert len(state.sessions[-1]) == 2
    assert state.sessions[-1][1].startswith(b"UID FETCH 7 ")


async def test_epoch_notice_after_examine_tag_is_not_part_of_examine_proof(service):
    app, state = service
    row = (await page(app)).json()["threads"][0]
    state.examine_followup = b"* OK [UIDVALIDITY 94] changed after EXAMINE\r\n"
    assert SELECTOR_FIELDS.isdisjoint((await page(app)).json()["threads"][0])

    rejected = await get(app, "/folders/message-body", headers={"X-Mail-Body-Binding": row["body_binding"]})
    assert rejected.status_code == 409
    assert state.sessions[-1] == [EXAMINE]


async def test_epoch_notice_during_count_enrichment_invalidates_list_selector(service):
    app, state = service
    state.count_examine_followup = b"* OK [UIDVALIDITY 94] changed during count refinement\r\n"
    rows = (await page(app, counts="full")).json()["threads"]
    assert SELECTOR_FIELDS.isdisjoint(rows[0])
    assert state.sessions[-1].count(EXAMINE) == 2  # Existing count check, not an opt-in read.
    assert SELECTOR_FIELDS <= (await page(app)).json()["threads"][0].keys()


@pytest.mark.parametrize("second_epoch", [b"81", b"82"])
async def test_full_counts_reexamine_of_source_preserves_selector_only_for_same_epoch(service, second_epoch):
    app, state = service
    state.count_examine_epoch = second_epoch
    legacy = (await page(app, with_body=False, counts="full")).json()
    opt_in = (await page(app, counts="full")).json()
    row, = opt_in["threads"]
    assert opt_in["uid_validity"] == 81
    assert state.sessions[-1] == state.sessions[-2]
    assert state.sessions[-1].count(EXAMINE) == 2
    if second_epoch == b"82":
        assert SELECTOR_FIELDS.isdisjoint(row)
        assert opt_in == legacy
    else:
        card = workspace_reader.read_body_selector(row["body_binding"], workspace_reader.reader_key())
        assert card is not None and card.uid_validity == 81 and card.uid == row["representative_uid"] == 7
        assert {k: v for k, v in row.items() if k not in SELECTOR_FIELDS} == legacy["threads"][0]


async def test_epoch_lookalike_in_header_and_mime_literals_is_not_a_notice(service):
    app, state = service
    state.literal_notice = b"* OK [UIDVALIDITY 94] message text\r\n* NO [UIDNOTSTICKY] more text\r\n"
    row, = (await page(app)).json()["threads"]
    assert row["representative_uid"] == 7
    body = await get(app, "/folders/message-body", headers={"X-Mail-Body-Binding": row["body_binding"]})
    assert body.status_code == 200, body.text
    assert body.json()["body_context"] == row["body_context"]
    assert all(text in body.json()["body_text"] for text in ("[UIDVALIDITY 94]", "[UIDNOTSTICKY]"))


async def test_archive_rows_are_not_body_bound(service, monkeypatch):
    app, state = service
    email = SimpleNamespace(
        id=7, uid=7, folder=PATH, subject="Local archive", sender="archive@example.test",
        received_at=datetime(2026, 11, 3, tzinfo=timezone.utc),
        is_read=False,
    )
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", True)
    monkeypatch.setattr(workspace, "archived_groups", AsyncMock(return_value=(81, [(email, [email])])))
    candidate = (await page(app)).json()
    assert candidate == (await page(app, with_body=False)).json()
    assert candidate["archived"] and SELECTOR_FIELDS.isdisjoint(candidate["threads"][0])
    assert not state.sessions
