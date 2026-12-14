"""Synthetic IMAP wire transcripts; no sockets, accounts, or mailbox writes."""

import asyncio
import re

import aioimaplib
import pytest

from src.mail import imap_client as imap
from src.mail.folder_browse import FOLDER_WINDOW

_FIELDS = b"MESSAGE-ID REFERENCES IN-REPLY-TO SUBJECT FROM DATE"


class _Wire:
    def __init__(self, protocol, respond):
        self.protocol = protocol
        self.respond = respond
        self.commands = []
        self.aborted = False

    def write(self, line):
        tag, command = line.removesuffix(b"\r\n").split(b" ", 1)
        self.commands.append(command)
        response = self.respond(command, tag)
        if response is not None:
            asyncio.get_running_loop().call_soon(self.protocol.data_received, response)

    def abort(self):
        if not self.aborted:
            self.aborted = True
            self.protocol.connection_lost(None)


def _session(respond):
    session = imap.IMAPClient("unused.invalid", 993, "synthetic", "synthetic")
    protocol = imap._FolderProtocol(asyncio.get_running_loop(), lambda _: session._connection_lost.set())
    transport = _Wire(protocol, respond)
    protocol.transport = transport
    protocol.state = aioimaplib.SELECTED  # Already authenticated and EXAMINEd.
    protocol.capabilities = {"IMAP4REV1", "SORT"}  # Greeting may advertise a different list.
    session.client = object.__new__(imap._FolderIMAP4)
    session.client.timeout = 30
    session.client.protocol = protocol
    return session, transport


def _finish(tag, payload=b"", status=b"OK"):
    return payload + tag + b" " + status + b" done\r\n"


def _numbers(prefix, values):
    return prefix + b" ".join(str(uid).encode() for uid in values) + b"\r\n"


def _fetch_row(seq, uid, internaldate, date=b"1 Jan 2030 00:00:00 +0000", fields=_FIELDS):
    data = b"Subject: Synthetic\r\nDate: " + date + b"\r\n\r\n"
    # Deliberately put FLAGS and UID after the literal. FETCH attribute order
    # is not prescribed, and UID FETCH rows need not follow SORT result order.
    date_attr = b'INTERNALDATE "' + internaldate + b'" ' if internaldate is not None else b""
    return (
        f"* {seq} FETCH (".encode() + date_attr
        + b"BODY[HEADER.FIELDS (" + fields + b")]<0> {"
        + str(len(data)).encode() + b"}\r\n" + data + f" FLAGS (\\Seen) UID {uid})\r\n".encode()
    )


def _mailbox_rows():
    rows = {
        uid: b"03-Nov-2026 12:00:00 +0000" if uid < 50 else b"02-Nov-2026 12:00:00 +0000"
        if uid in (50, 51) else b"01-Nov-2026 12:00:00 +0000"
        for uid in [*range(1, 61), 9000]
    }
    rows[51] = b"02-Nov-2026 07:00:00 -0500"
    return rows


def _ranked_newest_first():
    return [*range(49, 0, -1), 51, 50, 9000, *range(60, 51, -1)]


def _mailbox(
    rows, *, capability=b"SORT", sorted_uids=None, search_uids=None, missing_uid=None,
    sort_status=b"OK", invalid_sort=None, fields=_FIELDS, flags_update=b"",
):
    def respond(command, tag):
        if command == b"CAPABILITY":
            return _finish(tag, b"* CAPABILITY IMAP4rev1" + (b" " + capability if capability else b"") + b"\r\n")
        if command == b"UID SORT (ARRIVAL) US-ASCII ALL":
            payload = invalid_sort if invalid_sort is not None else _numbers(b"* SORT ", sorted_uids or ())
            return _finish(tag, payload if sort_status == b"OK" else b"", status=sort_status)
        if command == b"UID SEARCH ALL":
            return _finish(tag, _numbers(b"* SEARCH ", rows if search_uids is None else search_uids))
        match = re.fullmatch(
            rb"(UID )?FETCH ([0-9:,]+) \(UID FLAGS INTERNALDATE "
            rb"BODY\.PEEK\[HEADER\.FIELDS \(MESSAGE-ID REFERENCES IN-REPLY-TO SUBJECT FROM DATE\)\]<0\.16384>\)",
            command,
        )
        assert match, command
        if match[1]:
            selected = set(map(int, match[2].split(b",")))
            assert 0 < len(selected) <= FOLDER_WINDOW
            selected.discard(missing_uid)
        else:
            start, end = map(int, match[2].split(b":"))
            assert end - start < FOLDER_WINDOW
            selected = set(list(rows)[start - 1:end])
        payload = b"".join(
            _fetch_row(seq, uid, date, fields=fields)
            for seq, (uid, date) in enumerate(rows.items(), 1)
            if uid in selected
        )
        return _finish(tag, flags_update + payload + flags_update)

    return respond


@pytest.mark.parametrize("stale", [False, True])
async def test_sparse_unread_filter_finds_old_uids_without_loading_middle_window(stale):
    seen_date = b"03-Nov-2026 12:00:00 +0000"
    def respond(command, tag):
        if command == b"UID SEARCH UNSEEN":
            return _finish(tag, b"* SEARCH 3 119\r\n")
        if command == b"SEARCH UNSEEN":
            return _finish(tag, b"* SEARCH 4 119\r\n" if stale else b"* SEARCH 3 119\r\n")
        match = re.match(rb"FETCH (71:120|1:20) ", command)
        assert match, command
        start, end = map(int, match[1].split(b":"))
        rows = []
        for i in range(start, end + 1):
            wire = _fetch_row(i, i, seen_date)
            if i in (3, 119):
                wire = wire.replace(b"FLAGS (\\Seen)", b"FLAGS (\\Deleted)" if i == 3 else b"FLAGS ()")
            rows.append(wire)
        return _finish(tag, b"".join(rows))

    client, wire = _session(respond)
    if stale:
        with pytest.raises(imap.IMAPReceiptOrderUnavailable):
            await client.unread_source_windows(120, 0, "server")
        return
    windows, targets, total, order = await client.unread_source_windows(120, 0, "server")
    assert targets == {119, 3} and total == 2 and order == "server"
    assert [len(window) for window in windows] == [50, 20]
    assert len(wire.commands) == 4


async def test_sort_reverses_the_global_arrival_order_before_slicing():
    rows = _mailbox_rows()
    ranked = _ranked_newest_first()
    session, wire = _session(_mailbox(rows, capability=b"SORT=DISPLAY", sorted_uids=list(reversed(ranked))))
    pages = [await session.browse_received_headers(len(rows), offset) for offset in (0, FOLDER_WINDOW)]
    assert [header.uid for header in pages[0]] == ranked[:FOLDER_WINDOW]
    assert [header.uid for header in pages[1]] == ranked[FOLDER_WINDOW:]
    assert [pages[0][-1].uid, pages[1][0].uid] == [51, 50]  # tie straddles the boundary
    assert pages[1][1].uid == 9000  # newer UID acquired by moving an older message
    assert pages[1][1].received_at.year == 2026  # not the sender-controlled 2030 Date
    assert not pages[1][1].unread
    assert [command.split(b" ", 3)[:2] for command in wire.commands] == [
        [b"CAPABILITY"], [b"UID", b"SORT"], [b"UID", b"SEARCH"], [b"UID", b"FETCH"],
    ] * 2


async def test_legacy_sequence_window_still_returns_the_high_uid_on_its_first_page():
    rows = _mailbox_rows()
    session, wire = _session(_mailbox(rows))
    headers = await session.browse_folder_headers(len(rows), 0)
    assert [header.uid for header in headers] == [*range(12, 61), 9000]
    assert len(wire.commands) == 1 and wire.commands[0].startswith(b"FETCH 12:61 ")


@pytest.mark.parametrize("capability, status", [(b"", b"OK"), (b"SORTFOO", b"OK"), (b"SORT", b"BAD"), (b"SORT", b"NO")])
async def test_bounded_provider_fallback_scans_all_windows_before_slicing(capability, status):
    rows = _mailbox_rows()
    session, wire = _session(_mailbox(rows, capability=capability, sort_status=status))
    first = await session.browse_received_headers(len(rows), 0)
    second = await session.browse_received_headers(len(rows), FOLDER_WINDOW)
    assert [header.uid for header in first + second] == _ranked_newest_first()
    setup = [b"CAPABILITY"] + ([b"UID SORT"] if capability == b"SORT" else []) + [b"UID SEARCH ALL"]
    spans = [command.split(b" (", 1)[0] for command in wire.commands]
    assert spans == (setup + [
        b"UID FETCH " + b",".join(str(uid).encode() for uid in range(1, 51)),
        b"UID FETCH " + b",".join(str(uid).encode() for uid in [*range(51, 61), 9000]),
    ]) * 2


async def test_small_folder_without_receipt_date_requests_server_order():
    rows = {1: b"03-Nov-2026 12:00:00 +0000", 2: None, 9000: b"01-Nov-2026 12:00:00 +0000"}
    session, wire = _session(_mailbox(rows))
    with pytest.raises(imap.IMAPReceiptOrderFallback, match="dates"):
        await session.browse_received_headers(len(rows))
    assert [h.uid for h in await session.browse_server_headers(len(rows))] == list(rows)
    assert len(wire.commands) == 2 and all(command.startswith(b"FETCH 1:3 ") for command in wire.commands)
    assert await session.browse_received_headers(len(rows), 3) == []
    assert len(wire.commands) == 2


@pytest.mark.parametrize("fields", [b"MESSAGE-ID", b"SUBJECT MESSAGE-ID", b"TO", b"MESSAGE-ID MESSAGE-ID"])
async def test_header_field_echo_may_be_a_subset_but_not_unrequested_or_duplicate(fields):
    rows = {500: b"03-Nov-2026 12:00:00 +0000"}
    session, _ = _session(_mailbox(rows, fields=fields))
    if fields in (b"MESSAGE-ID", b"SUBJECT MESSAGE-ID"):
        # UID comes from the attributes after the header literal.
        assert [header.uid for header in await session.browse_received_headers(len(rows))] == [500]
    else:
        with pytest.raises(imap.IMAPReceiptOrderUnavailable, match="headers"):
            await session.browse_received_headers(len(rows))


async def test_late_invalid_internaldate_does_not_change_the_comparator_across_pages():
    rows = _mailbox_rows()
    ranked = _ranked_newest_first()
    rows[50] = b"invalid"  # first message on page two; Date fallback moves it to page one
    session, wire = _session(_mailbox(rows, sorted_uids=list(reversed(ranked))))
    first = await session.browse_received_headers(len(rows))
    assert [header.uid for header in first] == ranked[:FOLDER_WINDOW]
    with pytest.raises(imap.IMAPReceiptOrderFallback, match="inconsistent"):
        await session.browse_received_headers(len(rows), FOLDER_WINDOW)
    assert [command for command in wire.commands if command == b"UID SEARCH ALL"] == [b"UID SEARCH ALL"] * 2
    assert len(wire.commands) == 8  # no scan with a different comparator

    # An explicit restart serves two complete sequence windows instead.
    first_server = await session.browse_server_headers(len(rows), 0)
    second_server = await session.browse_server_headers(len(rows), FOLDER_WINDOW)
    assert [header.uid for header in [*second_server, *first_server]] == list(rows)
    assert {header.uid for header in first} & {header.uid for header in second_server}  # unsafe to append


async def test_bounded_scan_cannot_switch_to_date_order_for_a_multipage_folder():
    rows = _mailbox_rows()
    rows[50] = None
    session, _ = _session(_mailbox(rows, capability=b""))
    with pytest.raises(imap.IMAPReceiptOrderFallback, match="dates"):
        await session.browse_received_headers(len(rows), FOLDER_WINDOW)


@pytest.mark.parametrize("capability, status", [(b"SORT", b"NO [NOPERM]"), (b"SORT", b"NO [UNAVAILABLE]")])
async def test_sort_rejection_without_known_unsupported_code_does_not_fall_back(capability, status):
    rows = _mailbox_rows()
    session, wire = _session(_mailbox(rows, capability=capability, sort_status=status))
    with pytest.raises(imap.IMAPReceiptOrderUnavailable) as exc:
        await session.browse_received_headers(len(rows))
    assert not isinstance(exc.value, imap.IMAPReceiptOrderFallback)
    assert len(wire.commands) == 2


@pytest.mark.parametrize("uid_attr", [b"", b" UID 9000"])
async def test_unsolicited_flag_updates_do_not_count_as_fetched_headers(uid_attr):
    rows = _mailbox_rows()
    updates = b"* 61 FETCH (FLAGS (\\Answered)" + uid_attr + b")\r\n"
    session, _ = _session(_mailbox(rows, sorted_uids=list(reversed(_ranked_newest_first())), flags_update=updates))
    page = await session.browse_received_headers(len(rows))
    assert [header.uid for header in page] == _ranked_newest_first()[:FOLDER_WINDOW]
    assert not page[0].unread
    assert [header.uid for header in await session.browse_server_headers(len(rows))][-1] == 9000


async def test_unsolicited_flag_update_cannot_replace_missing_header():
    rows = _mailbox_rows()
    updates = b"* 51 FETCH (UID 51 FLAGS (\\Seen))\r\n"
    session, _ = _session(_mailbox(
        rows, sorted_uids=list(reversed(_ranked_newest_first())), missing_uid=51, flags_update=updates,
    ))
    with pytest.raises(imap.IMAPReceiptOrderUnavailable, match="headers") as exc:
        await session.browse_received_headers(len(rows))
    assert not isinstance(exc.value, imap.IMAPReceiptOrderFallback)


async def test_unsupported_oversize_does_not_fetch_a_misleading_sequence_page():
    session, wire = _session(_mailbox({}, capability=b""))
    with pytest.raises(imap.IMAPReceiptOrderFallback, match="SORT"):
        await session.browse_received_headers(imap._RECEIPT_SCAN_LIMIT + 1)
    assert wire.commands == [b"CAPABILITY"]


async def test_folder_above_absolute_sort_limit_sends_no_command():
    session, wire = _session(_mailbox({}))
    with pytest.raises(imap.IMAPReceiptOrderFallback, match="limit"):
        await session.browse_received_headers(imap._RECEIPT_SORT_LIMIT + 1)
    assert wire.commands == []


async def test_folder_above_sort_limit_still_has_a_bounded_server_page():
    total = imap._RECEIPT_SORT_LIMIT + 1

    def respond(command, tag):
        start = total - FOLDER_WINDOW + 1
        assert command.startswith(f"FETCH {start}:{total} ".encode())
        return _finish(tag, b"".join(
            _fetch_row(seq, seq + 500, b"03-Nov-2026 12:00:00 +0000")
            for seq in range(start, total + 1)
        ))

    session, wire = _session(respond)
    with pytest.raises(imap.IMAPReceiptOrderFallback):
        await session.browse_received_headers(total)
    headers = await session.browse_server_headers(total)
    assert len(headers) == FOLDER_WINDOW and headers[-1].uid == total + 500
    assert len(wire.commands) == 1


@pytest.mark.parametrize("bad_uid", [0, 2**32, 50, 9010])
async def test_rejects_invalid_duplicate_or_nonmember_sorted_uid_even_outside_page(bad_uid):
    rows = _mailbox_rows()
    ranked = _ranked_newest_first()
    ranked[-1] = bad_uid  # not in the first page, but still part of the returned SORT set
    session, wire = _session(_mailbox(rows, sorted_uids=list(reversed(ranked))))
    with pytest.raises(imap.IMAPReceiptOrderUnavailable):
        await session.browse_received_headers(len(rows))
    assert not any(command.startswith(b"UID FETCH") for command in wire.commands)


async def test_missing_requested_uid_cannot_silently_shorten_sorted_page():
    rows = _mailbox_rows()
    session, wire = _session(_mailbox(rows, sorted_uids=list(reversed(_ranked_newest_first())), missing_uid=51))
    with pytest.raises(imap.IMAPReceiptOrderUnavailable, match="headers"):
        await session.browse_received_headers(len(rows))
    assert len(wire.commands) == 4


async def test_sort_wire_limit_aborts_before_buffering_an_oversize_partial_line():
    rows = _mailbox_rows()
    session, wire = _session(_mailbox(rows, invalid_sort=b"* SORT " + b"1 " * 5000))
    with pytest.raises(ConnectionError, match="lost"):
        await session.browse_received_headers(len(rows))
    assert wire.aborted
    assert not session.client.protocol.incomplete_line


async def test_deadline_aborts_pending_command(monkeypatch):
    def respond(command, tag):
        assert command == b"CAPABILITY"
        return None

    monkeypatch.setattr(imap, "_RECEIPT_TIMEOUT_SECONDS", 0.01)
    session, wire = _session(respond)
    with pytest.raises(TimeoutError):
        await session.browse_received_headers(FOLDER_WINDOW + 1)
    assert wire.aborted
