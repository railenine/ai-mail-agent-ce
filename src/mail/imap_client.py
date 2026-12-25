"""IMAP client wrapper with IDLE support for real-time email monitoring."""

import asyncio
import email
import logging
import re
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from email.errors import MessageError
from email.header import decode_header
from email.message import Message
from functools import partial
from hashlib import sha256
from itertools import islice
from typing import Any, Dict, List, Optional

import aioimaplib

from src.mail.archive_attachments import MAX_ORIGINAL_BYTES, is_original_sha256
from src.mail.folder_browse import (
    BODY_LIMIT,
    FOLDER_WINDOW,
    FolderHeader,
    _fetch_literals,
    _received_at,
    bounded_folder_literal,
    complete_folder_message,
    parse_exact_reader_message,
    parse_folder_headers,
    parse_folder_messages,
    parse_header_literals,
    parse_reader_header_row,
)
from src.mail.folders import MailboxFolder, parse_folders
from src.mail.html_preview import ImageBudget
from src.mail.mail_work import run_mail_work
from src.mail.archive_delta import parse_modseq_fetch
from src.mail.reader_headers import parse_reader_headers
from src.mail.imap_move import (
    IMAPMoveError,
    IMAPMoveResult,
    authenticated_capabilities,
    check_move_selection,
    confirmed_move,
    examine_identity,
    listed_mailbox,
    listed_trash,
    listed_move_folders,
    mailbox_wire_key,
    move_folder_listing,
    search_uids,
    valid_uid,
)
from src.mail.imap_sections import (
    MAX_MESSAGE_SIZE,
    SECTION,
    SECTION_CHUNK_BYTES,
    SECTION_HEADER_LIMIT,
    STRUCTURE_LIMIT,
    attachment_structure_uids,
    parse_body_structure,
    section_literal,
)

logger = logging.getLogger(__name__)
MOVE_ID_BATCH = 4
MOVE_SEARCH_MATCH_LIMIT = 30
_MOVE_SEARCH_WIRE_LIMIT = 32_768
_MOVE_SEARCH_ID = re.compile(r"<[^\s<>\x00-\x1f\x7f]{1,240}>")
_HEADER_FIELDS = b"MESSAGE-ID REFERENCES IN-REPLY-TO SUBJECT FROM DATE"
_HEADER_FIELD_SET = frozenset(_HEADER_FIELDS.split())
_HEADER_LIMIT = 16_384
_HEADER_PEEK = f"BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS.decode()})]<0.{_HEADER_LIMIT}>"
_THREAD_HEADERS = f"(UID FLAGS INTERNALDATE {_HEADER_PEEK})"
_MOVE_HEADERS = f"(UID INTERNALDATE {_HEADER_PEEK})"
_READER_FIELD_SET = _HEADER_FIELD_SET | {b"TO", b"CC"}
_READER_HEADERS = (
    f"(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS.decode()} TO CC)]<0.{_HEADER_LIMIT}>)"
)
_HEADER_FETCH = re.compile(
    rb"^[1-9][0-9]* FETCH \((.*?)BODY\[HEADER\.FIELDS \(([^)]*)\)\]<0> \{([0-9]{1,5})\}$", re.I,
)
_HEADER_ATTRIBUTE = re.compile(
    rb' *(?:(UID) ([1-9][0-9]{0,9})|(INTERNALDATE) "[^"\r\n]+"|(FLAGS) \([^)\r\n]*\))(?= |$)', re.I,
)
_STATUS = re.compile(rb"STATUS\s+.+?\s+\((?P<items>[^)]*)\)", re.I)
_STATUS_UNSEEN = re.compile(rb"UNSEEN\s+(\d+)", re.I)
_SECTION_COMMAND_TIMEOUT_SECONDS = 15
_RECEIPT_TIMEOUT_SECONDS = 15
_RECEIPT_SCAN_LIMIT = 5 * FOLDER_WINDOW
_RECEIPT_SORT_LIMIT = 100_000
_RECEIPT_HEADER_WIRE_LIMIT = FOLDER_WINDOW * (_HEADER_LIMIT + 2048) + 4096
_RECEIPT_HEADER_LINE_LIMIT = 4 * FOLDER_WINDOW + 16
_RECEIPT_NUMBER = re.compile(rb"[1-9][0-9]{0,9}")
_FLAGS_UPDATE = re.compile(
    rb"([1-9][0-9]{0,9}) FETCH \((?:UID ([1-9][0-9]{0,9}) )?FLAGS \([^)\r\n]*\)"
    rb"(?: UID ([1-9][0-9]{0,9}))?\)", re.I,
)
_ARCHIVE_FLAGS = re.compile(
    rb"([1-9][0-9]{0,9}) FETCH \((?:UID ([1-9][0-9]{0,9}) )?FLAGS \(([^()\r\n]*)\)"
    rb"(?: UID ([1-9][0-9]{0,9}))?\)", re.I,
)
_ARCHIVE_FLAG = re.compile(rb'\\?[^\x00-\x20\x7f-\xff(){%*"\\\]]+')
_MEMBERSHIP_UPDATE = re.compile(rb"^\* (?:[0-9]+ (?:EXISTS|EXPUNGE)|VANISHED)\b", re.I)
_EPOCH_RESPONSE_CODE = re.compile(rb"^\[(?:UIDVALIDITY|UIDNOTSTICKY)(?: |\])", re.I)
_UNTAGGED_EPOCH_STATUS = re.compile(rb"^\* (OK|NO|BAD) +", re.I)
_EXACT_UIDVALIDITY_CODE = re.compile(rb"^\[UIDVALIDITY ([1-9][0-9]{0,9})\](?: |$)", re.I)


def _checkpoint(lines, total):
    """Only trust a single structured code of each type in an exact EXAMINE."""
    codes = {}
    for line in lines:
        if not re.match(rb"(?:\* )?(?:OK|NO|BAD) +\[(?:UIDNEXT|HIGHESTMODSEQ|NOMODSEQ)\b", line, re.I):
            continue
        match = re.match(rb"(?:\* )?OK \[(UIDNEXT|HIGHESTMODSEQ) ([1-9][0-9]{0,18})\](?: |$)", line, re.I)
        if not match or match[1].upper() in codes:
            return None
        codes[match[1].upper()] = int(match[2])
    uidnext, highest = codes.get(b"UIDNEXT", 0), codes.get(b"HIGHESTMODSEQ", 0)
    if total < uidnext < 2**32 and 0 < highest < 2**63:
        return uidnext, highest
    return None


class IMAPReceiptOrderUnavailable(ConnectionError):
    """The mailbox cannot be paged reliably within the receipt-order limits."""


# Keep the network window large but release the shared parser between
# chunks. Each FETCH literal includes its suffix (which can carry the UID).
_HEADER_CHUNK = 32
_FLAG_CHUNK = 250


async def _decode_headers(lines) -> list[FolderHeader]:
    literals = _fetch_literals(lines)
    headers = {}
    while batch := list(islice(literals, _HEADER_CHUNK)):
        decoded = await run_mail_work(parse_header_literals, batch)
        headers.update((header.uid, header) for header in decoded)
    return sorted(headers.values(), key=lambda header: header.uid)


def _flag_rows(lines, start, stop):
    rows = {}
    error = "Incomplete or inconsistent archive flag scan"
    for line in lines:
        match = _ARCHIVE_FLAGS.fullmatch(line)
        if not match and b"MODSEQ (" in line.upper():
            try:
                seq, uid, mod, unread = parse_modseq_fetch(line)
            except ConnectionError as exc:
                raise IMAPReceiptOrderUnavailable(error) from exc
            if not start <= seq <= stop or seq in rows or not valid_uid(uid) or mod > 2**63 - 1:
                raise IMAPReceiptOrderUnavailable(error)
            rows[seq] = (uid, unread)
            continue
        if not match or bool(match[2]) == bool(match[4]):
            raise IMAPReceiptOrderUnavailable(error)
        seq, uid = int(match[1]), int(match[2] or match[4])
        flags = match[3].lower().split(b" ") if match[3] else []
        if (not start <= seq <= stop or seq in rows or not valid_uid(uid)
                or not all(map(_ARCHIVE_FLAG.fullmatch, flags))):
            raise IMAPReceiptOrderUnavailable(error)
        rows[seq] = (uid, rb"\seen" not in flags)
    return rows


class IMAPReceiptOrderFallback(IMAPReceiptOrderUnavailable):
    """Only ordering was unavailable; the examined session remains usable."""

    def __init__(self, message: str, *, scanned: int = 0):
        super().__init__(message)
        self.scanned = scanned


class IMAPReaderMetadataUnavailable(RuntimeError):
    """Retry the conversation in eager mode rather than guess at card metadata."""


class IMAPFolderUnavailable(ConnectionError):
    """The server explicitly declined EXAMINE for this listed folder."""


class ReceiptHeaders(list[FolderHeader]):
    """Chronological page and optional evidence for bounded count reuse."""

    def __init__(
        self, page: list[FolderHeader], complete: list[FolderHeader] | None = None,
        *, other_uids: tuple[int, ...] | None = None,
    ):
        super().__init__(page)
        self.complete = complete
        self.other_uids = other_uids


def _receipt_key(header: FolderHeader):
    return (header.received_at is not None, header.received_at, header.uid)


def _receipt_uid_list(response, total: int) -> list[int]:
    if response.result != "OK" or len(response.lines) != 2 or len(response.lines[0]) > 11 * total:
        raise IMAPReceiptOrderUnavailable("Incomplete IMAP receipt-order UID list")
    tokens = response.lines[0].split(b" ", total)
    if len(tokens) != total or not all(map(_RECEIPT_NUMBER.fullmatch, tokens)):
        raise IMAPReceiptOrderUnavailable("Invalid IMAP receipt-order UID list")
    uids = list(map(int, tokens))
    if len(set(uids)) != total or not all(map(valid_uid, uids)):
        raise IMAPReceiptOrderUnavailable("Invalid IMAP receipt-order UID set")
    return uids


def _receipt_headers(
    response, expected: range | set[int], *, reader: bool = False,
) -> tuple[list[FolderHeader] | list[dict], bool]:
    """Check one exact header per requested position or UID before decoding."""
    error = "Incomplete or inconsistent IMAP receipt-order headers"
    if response.result != "OK" or not response.lines:
        raise IMAPReceiptOrderUnavailable(error)
    if reader and _EPOCH_RESPONSE_CODE.match(response.lines[-1]):
        raise IMAPReceiptOrderUnavailable(error)
    headers_by_seq = {}
    seen_uids = set()
    all_internal_dates = True
    index = 0
    while index < len(response.lines) - 1:
        update = _FLAGS_UPDATE.fullmatch(response.lines[index])
        if update:
            if (update[2] and update[3]) or not all(valid_uid(int(n)) for n in update.groups() if n):
                raise IMAPReceiptOrderUnavailable(error)
            # An unsolicited flag change has no header literal and cannot
            # substitute for a requested row. The solicited FLAGS are used.
            index += 1
            continue
        if index + 3 >= len(response.lines):
            raise IMAPReceiptOrderUnavailable(error)
        start, raw, end = map(bytes, response.lines[index:index + 3])
        index += 3
        seq_token = start.partition(b" ")[0]
        marker = _HEADER_FETCH.fullmatch(start)
        fields = marker[2].upper().split() if marker else []
        wanted_fields = _READER_FIELD_SET if reader else _HEADER_FIELD_SET
        # Some providers echo only a subset of the requested fields. This
        # can limit grouping metadata, but does not identify the row: the
        # actual UID is validated independently, including a trailing UID.
        if (
            not _RECEIPT_NUMBER.fullmatch(seq_token) or not marker
            or not fields or len(set(fields)) != len(fields) or not wanted_fields.issuperset(fields)
            or not 0 < len(raw) == int(marker[3]) <= _HEADER_LIMIT
            or (reader and (set(fields) != wanted_fields or len(raw) == _HEADER_LIMIT))
            or not end.endswith(b")")
        ):
            raise IMAPReceiptOrderUnavailable(error)
        seq = int(seq_token)
        attrs = marker[1] + b" " + end[:-1]
        remaining = attrs
        keys = {}
        while remaining.strip(b" "):
            match = _HEADER_ATTRIBUTE.match(remaining)
            if not match:
                raise IMAPReceiptOrderUnavailable(error)
            key = (match[1] or match[3] or match[4]).upper()
            if key in keys:
                raise IMAPReceiptOrderUnavailable(error)
            keys[key] = match[2]
            remaining = remaining[match.end():]
        uid = int(keys.get(b"UID", b"0"))
        if (
            not valid_uid(seq) or seq in headers_by_seq or not valid_uid(uid) or uid in seen_uids
            or (seq if isinstance(expected, range) else uid) not in expected
        ):
            raise IMAPReceiptOrderUnavailable(error)
        try:
            all_internal_dates &= _received_at(attrs, {}) is not None
            if reader:
                if b"FLAGS" not in keys or b"INTERNALDATE" not in keys:
                    raise ValueError("Missing reader FETCH attributes")
                header = parse_reader_header_row(uid, attrs, raw)
            else:
                decoded = parse_folder_headers([start, raw, end])
                if len(decoded) != 1 or decoded[0].uid != uid:
                    raise ValueError("Unexpected header UID")
                header = decoded[0]
        except (AttributeError, IndexError, LookupError, MessageError, RecursionError, TypeError, ValueError) as exc:
            raise IMAPReceiptOrderUnavailable(error) from exc
        headers_by_seq[seq] = header
        seen_uids.add(uid)
    headers = [headers_by_seq[seq] for seq in sorted(headers_by_seq)]
    ordered_uids = [header["uid"] if reader else header.uid for header in headers]
    if len(headers) != len(expected) or any(left >= right for left, right in zip(ordered_uids, ordered_uids[1:])):
        raise IMAPReceiptOrderUnavailable(error)
    return headers, all_internal_dates


def searchable_move_id(value: str) -> bool:
    return value.isascii() and _MOVE_SEARCH_ID.fullmatch(value) is not None


def _parse_move_headers(lines: list[bytes], requested: set[int]) -> list[FolderHeader]:
    if len(lines) != 3 * len(requested):
        raise IMAPMoveError("stale_source")
    seen = set()
    headers = []
    for index in range(0, len(lines), 3):
        start, raw, end = map(bytes, lines[index:index + 3])
        marker = _HEADER_FETCH.fullmatch(start)
        if (
            not marker or sorted(marker[2].upper().split()) != sorted(_HEADER_FIELDS.split())
            or int(marker[3]) != len(raw) or len(raw) >= _HEADER_LIMIT
            or not (raw == b"\r\n" or raw.endswith(b"\r\n\r\n"))
            or not end.endswith(b")")
        ):
            raise IMAPMoveError("stale_source")
        attrs = marker[1] + b" " + end[:-1]
        keys = {}
        while attrs.strip(b" "):
            match = _HEADER_ATTRIBUTE.match(attrs)
            if not match:
                raise IMAPMoveError("stale_source")
            key = (match[1] or match[3] or match[4]).upper()
            if key in keys:
                raise IMAPMoveError("stale_source")
            keys[key] = match[2]
            attrs = attrs[match.end():]
        if b"UID" not in keys or b"INTERNALDATE" not in keys:
            raise IMAPMoveError("stale_source")
        uid = int(keys[b"UID"])
        if uid not in requested or uid in seen:
            raise IMAPMoveError("stale_source")
        try:
            decoded = parse_folder_headers([start, raw, end])
        except (AttributeError, LookupError, RecursionError, ValueError) as exc:
            raise IMAPMoveError("stale_source") from exc
        if len(decoded) != 1 or decoded[0].uid != uid or decoded[0].received_at is None:
            raise IMAPMoveError("stale_source")
        seen.add(uid)
        headers.append(decoded[0])
    return headers


class _FolderProtocol(aioimaplib.IMAP4ClientProtocol):
    move_send_attempted = False
    section_budget = None
    section_literal_limit = 0
    section_lines = 0
    section_line_limit = 100
    archive_count: int | None = None
    archive_invalidated = False
    expect_earlier = False
    unexpected_epoch_revision = 0
    unexpected_uid_validity = None

    def _examining(self) -> bool:
        return self.pending_sync_command is not None and self.pending_sync_command.name == "EXAMINE"

    def _observe_unexpected_epoch(self, status: bytes, text: bytes) -> None:
        if self._examining() or not _EPOCH_RESPONSE_CODE.match(text):
            return
        self.archive_invalidated = True
        self.unexpected_epoch_revision += 1
        match = _EXACT_UIDVALIDITY_CODE.match(text) if status.upper() == b"OK" else None
        validity = int(match[1]) if match else None
        self.unexpected_uid_validity = validity if valid_uid(validity) else None

    def data_received(self, data: bytes) -> None:
        if self.section_budget is None:
            return super().data_received(data)
        # Enforce the network budget *before* aioimaplib collects literals.
        self.section_budget -= len(data)
        if self.section_budget < 0:
            self.transport.abort()
            return
        # Use the same framing as aioimaplib, without logging attachment bytes.
        try:
            self._handle_responses(self.incomplete_line + data, self._handle_line, self.current_command)
        except aioimaplib.IncompleteRead as exc:
            self.current_command, self.incomplete_line = exc.cmd, exc.data
        except _SectionWireLimit:
            self.transport.abort()
        else:
            self.incomplete_line, self.current_command = b"", None

    def _handle_line(self, line: bytes, current_cmd):
        # The parser consumes literal bytes separately, before this line callback.
        # Observe status before aioimaplib can discard an unsolicited response.
        # RFC 7162 historical removals belong to this UID FETCH. A live
        # VANISHED, EXPUNGE or EXISTS still invalidates the observation.
        earlier = (self.expect_earlier is True and line.upper().startswith(b"* VANISHED (EARLIER) ")
                   and self.pending_async_commands.get("FETCH") is not None)
        if not earlier and _MEMBERSHIP_UPDATE.match(line) and not self._examining():
            self.archive_invalidated = True
        if status := _UNTAGGED_EPOCH_STATUS.match(line):
            self._observe_unexpected_epoch(status[1], line[status.end():])
        if self.section_budget is not None:
            self.section_lines += 1
            marker = re.search(rb"\{([0-9]+)\}$", line)
            if self.section_lines > self.section_line_limit or (marker and (
                len(marker[1]) > 10 or int(marker[1]) > self.section_literal_limit
            )):
                raise _SectionWireLimit
        return super()._handle_line(line, current_cmd)

    def _response_done(self, line: bytes) -> None:
        _, _, response = line.partition(b" ")
        status, _, text = response.partition(b" ")
        self._observe_unexpected_epoch(status, text)
        super()._response_done(line)

    def send(self, line: str, scrub: str = None) -> None:
        if self.pending_sync_command is not None and self.pending_sync_command.name == "MOVE":
            if self.transport is None or self.transport.is_closing():
                raise ConnectionError("IMAP transport closed before UID MOVE")
            # This is the write boundary. After attempting to send, even a
            # transport error cannot safely be treated as a rejected move.
            self.move_send_attempted = True
        super().send(line, scrub)

    def _untagged_response(self, line: bytes):
        # aioimaplib 1.1 removes every "* " in a line, including from quoted
        # LIST names. Preserve the exact mailbox name returned by the server.
        if line.startswith(b"* "):
            if self.section_budget is not None and (
                re.match(rb"[1-9][0-9]* FETCH \(", line[2:], re.I)
                or (self.expect_earlier is True and line.upper().startswith(b"* VANISHED "))
            ):
                if command := self.pending_async_commands.get("FETCH"):
                    command.append_to_resp(line[2:])
                    return command
            if self.pending_sync_command is not None:
                self.pending_sync_command.append_to_resp(line[2:])
                return self.pending_sync_command
            kind, _, payload = line[2:].partition(b" ")
            if kind.upper() in {b"LIST", b"CAPABILITY"}:
                if command := self.pending_async_commands.get(kind.decode("ascii").upper()):
                    command.append_to_resp(payload)
                    return command
        return super()._untagged_response(line)


class _SectionWireLimit(Exception):
    pass


class _FolderIMAP4(aioimaplib.IMAP4):
    def create_client(self, host, port, loop, conn_lost_cb, ssl_context):
        # Keep the connection task so a cancelled preflight cannot leave a
        # transport that connects after the move session has been cleaned up.
        loop = loop or asyncio.get_running_loop()
        self.protocol = _FolderProtocol(loop, conn_lost_cb)
        self.connection_task = loop.create_task(
            loop.create_connection(lambda: self.protocol, host, port, ssl=ssl_context),
        )


@dataclass(frozen=True)
class _ReaderPageIdentity:
    wire_key: bytes
    uid_validity: int
    revision: int


class IMAPClient:
    """Async IMAP client with IDLE mode support."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        use_ssl: bool = True,
        mailbox: str = "INBOX",
    ):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_ssl = use_ssl
        self.mailbox = mailbox
        self.client: Optional[aioimaplib.IMAP4] = None
        self._connection_lost = asyncio.Event()
        self._selected = False
        self.archive_resync = None
        self.archive_checkpoint = None
        self._reader_epoch_revision: int | None = None
        self.image_budget = ImageBudget()
        self._image_budget_lock = asyncio.Lock()
        self._reader_page_identity: _ReaderPageIdentity | None = None

    @property
    def mailbox_epoch_revision(self) -> int | None:
        protocol = self.client.protocol if self.client else None
        return protocol.unexpected_epoch_revision if isinstance(protocol, _FolderProtocol) else None

    def unexpected_uid_validity_since(self, revision: int | None) -> int | None:
        """Return proof only for one exact OK response since the known revision."""
        protocol = self.client.protocol if self.client else None
        if revision is not None and isinstance(protocol, _FolderProtocol):
            if protocol.unexpected_epoch_revision == revision + 1:
                return protocol.unexpected_uid_validity
        return None

    @property
    def reader_identity_intact(self) -> bool:
        return self._reader_epoch_revision is not None and self._reader_epoch_revision == self.mailbox_epoch_revision

    @property
    def reader_page_identity_intact(self) -> bool:
        page = self._reader_page_identity
        return page is not None and page.revision == self.mailbox_epoch_revision

    @property
    def is_connected(self) -> bool:
        return self._selected and not self._connection_lost.is_set()

    async def connect(self, *, select_mailbox: bool = True) -> None:
        client_type = aioimaplib.IMAP4 if select_mailbox else _FolderIMAP4
        await self._connect(select_mailbox=select_mailbox, client_type=client_type)

    @asynccontextmanager
    async def move_probe_session(self) -> AsyncIterator["IMAPClient"]:
        """Isolate optional read-only MOVE discovery from the census session."""
        session = IMAPClient(self.host, self.port, self.username, self.password, use_ssl=self.use_ssl)
        try:
            await session.connect(select_mailbox=False)
            yield session
        finally:
            # A timed-out SEARCH may have a pending command or an aborted
            # transport. Do not wait for LOGOUT on the optional path.
            await session.disconnect(logout=False)

    async def _connect(self, *, select_mailbox: bool, client_type: type[aioimaplib.IMAP4]) -> None:
        """Connect and authenticate to IMAP server."""
        self.archive_resync = self.archive_checkpoint = None
        lost = self._connection_lost = asyncio.Event()
        self._selected = False
        # IMAP4_SSL in aioimaplib 1.1 does not expose the disconnect callback.
        self.client = client_type(
            host=self.host,
            port=self.port,
            timeout=30,
            conn_lost_cb=lambda _: lost.set(),
            ssl_context=ssl.create_default_context() if self.use_ssl else None,
        )

        if isinstance(self.client, _FolderIMAP4):
            await asyncio.wait_for(asyncio.shield(self.client.connection_task), timeout=self.client.timeout)
        await self._while_connected(self.client.wait_hello_from_server())
        response = await self._while_connected(self.client.login(self.username, self.password))
        if response.result != "OK":
            raise ConnectionError("IMAP login failed")

        if select_mailbox:
            response = await self._while_connected(self.client.select(self.mailbox))
            if response.result != "OK":
                raise ConnectionError("Failed to select IMAP mailbox")
            self._selected = True

        logger.info("Connected to IMAP server %s:%d", self.host, self.port)

    async def list_folders(self) -> list[MailboxFolder]:
        """List mailbox names without selecting a mailbox or reading messages."""
        return parse_folders(await self._list_folder_rows())

    async def create_listed_folder(self, name, parent, blocked_paths):
        """Create once, preserving the listed parent's wire identity and verifying the result."""
        from src.mail.physical_folders import FolderProblem, children_allowed, folder_named, new_path, wire_component
        _, before = await self.list_reader_folders(discover_move=False)
        if parent in blocked_paths:
            raise FolderProblem("folder_name_conflict")
        p = folder_named(before, parent) if parent is not None else None
        if parent is not None and not p:
            raise FolderProblem("parent_not_found", 404)
        if p and not children_allowed(p):
            raise FolderProblem("parent_cannot_have_children")
        if p:
            delimiter = p.delimiter
        else:
            root = folder_named(before, "INBOX")
            choices = {f.delimiter for f in before}
            if not root and len(choices) != 1:
                raise FolderProblem("unknown_hierarchy")
            delimiter = root.delimiter if root else choices.pop()
        path = new_path(name, p.path if p else None, delimiter)
        if path in blocked_paths:
            raise FolderProblem("folder_name_conflict")
        existing = folder_named(before, path)
        if existing:
            if not existing.selectable:
                raise FolderProblem("folder_name_conflict")
            return existing, False
        capabilities = self.client.protocol.capabilities
        utf8 = "IMAP4REV2" in capabilities or "UTF8=ONLY" in capabilities
        leaf = name.encode("utf-8") if utf8 else wire_component(name)
        wire = (p.wire_name + delimiter.encode("ascii") if p else b"") + leaf
        target = MailboxFolder(path, delimiter, True, wire_name=wire)
        try:
            quoted = target.quoted_name()
        except (ValueError, UnicodeError) as exc:
            raise FolderProblem("invalid_folder_name", 422) from exc
        result = await self._while_connected(self.client.protocol.simple_command("CREATE", quoted))
        _, after = await self.list_reader_folders(discover_move=False)
        actual = folder_named(after, path)
        if actual and actual.selectable and actual.wire_name == wire:
            return actual, result.result == "OK"
        raise FolderProblem("create_unconfirmed" if result.result == "OK" else "create_refused",
                            503 if result.result == "OK" else 409)

    async def _list_folder_rows(self, *, special_use: bool = False) -> list[bytes]:
        client = self.client
        if not client:
            raise ConnectionError("Not connected to IMAP server")
        if self._connection_lost.is_set():
            raise ConnectionError("IMAP connection lost")
        if special_use:
            # Ordinary LIST is allowed to omit special-use attributes.
            response = await self._while_connected(asyncio.wait_for(
                client.protocol.simple_command("LIST", '""', '"*"', "RETURN (SPECIAL-USE)"), timeout=client.timeout,
            ))
        else:
            response = await self._while_connected(client.list('""', '"*"'))
        if response.result != "OK" or not response.lines:
            if special_use:
                raise IMAPMoveError("imap_unavailable")
            raise ConnectionError("IMAP LIST failed")
        return response.lines[:-1]

    async def _discover_move_folder_rows(self) -> tuple[bool, list[bytes]]:
        client = self.client
        if not client:
            raise ConnectionError("Not connected to IMAP server")
        if self._connection_lost.is_set():
            raise ConnectionError("IMAP connection lost")
        protocol = client.protocol
        # Refresh after authentication: greeting capabilities need not match.
        response = await self._while_connected(asyncio.wait_for(
            protocol.execute(aioimaplib.Command("CAPABILITY", protocol.new_tag(), loop=protocol.loop)),
            timeout=client.timeout,
        ))
        if response.result != "OK":
            raise IMAPMoveError("imap_unavailable")
        capabilities = authenticated_capabilities(response.lines)
        protocol.capabilities = capabilities
        # UIDPLUS provides the COPYUID receipt needed to confirm exact identity.
        supports_move = {"MOVE", "UIDPLUS"} <= capabilities
        if not supports_move:
            return False, []
        return True, await self._list_folder_rows(special_use="SPECIAL-USE" in capabilities)

    async def discover_move_folders(self) -> tuple[bool, list[MailboxFolder]]:
        """Discover MOVE + UIDPLUS and list targets without selecting or writing.

        If discovery is rejected or malformed, hide MOVE and use normal LIST.
        Transport errors propagate as they do for ordinary folder browsing.
        """
        supports_move, rows = await self._try_discover_move_folder_rows()
        if not supports_move:
            return False, await self.list_folders()
        return True, parse_folders(rows)

    async def _try_discover_move_folder_rows(self) -> tuple[bool, list[bytes]]:
        try:
            return await self._discover_move_folder_rows()
        except IMAPMoveError:
            return False, []

    async def list_folders_with_reader_identity(
        self, path: str, *, discover_move: bool,
    ) -> tuple[bool, list[MailboxFolder], bytes | None]:
        """Keep legacy browsing, but only vouch for an unambiguous raw LIST name."""
        supports_move, rows = await self._try_discover_move_folder_rows() if discover_move else (False, [])
        if not supports_move:
            rows = await self._list_folder_rows()
        folders = parse_folders(rows)
        try:
            wire = listed_mailbox(move_folder_listing(rows), path).wire_name or None
        except IMAPMoveError:
            wire = None
        return supports_move, folders, wire

    async def list_reader_folders(self, *, discover_move: bool) -> tuple[bool, list[MailboxFolder]]:
        """Keep raw LIST identities separate until the history reader verifies them."""
        supports_move, rows = await self._try_discover_move_folder_rows() if discover_move else (False, [])
        if not supports_move:
            rows = await self._list_folder_rows()
        try:
            return supports_move, move_folder_listing(rows)
        except IMAPMoveError as exc:
            raise IMAPReaderMetadataUnavailable("Cannot verify reader folders") from exc

    async def mark_folder_uid_seen(self, folder: MailboxFolder, uid_validity: int, uid: int) -> None:
        """Set only Seen for the exact persistent UID on this dedicated session."""
        if not self.client or not valid_uid(uid) or not valid_uid(uid_validity):
            raise IMAPMoveError("invalid_source_identity")
        selected = await self._while_connected(self.client.select(folder.quoted_name()))
        if selected.result != "OK":
            raise IMAPMoveError("source_not_read_write")
        check_move_selection(selected.lines, uid_validity)
        revision = self.mailbox_epoch_revision
        if await self.search_move_uids({uid}) != {uid} or self.mailbox_epoch_revision != revision:
            raise IMAPMoveError("stale_source")
        stored = await self._while_connected(self.client.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Seen)"))
        if stored.result != "OK":
            raise IMAPMoveError("imap_unavailable")
        # A tagged OK alone is also returned when a UID no longer exists.
        checked = await self._while_connected(self.client.uid_search("UID", str(uid), "SEEN", charset=None))
        if (checked.result != "OK" or self.mailbox_epoch_revision != revision
                or search_uids(checked.lines, limit=1, error="stale_source") != {uid}):
            raise IMAPMoveError("stale_source")

    async def folder_unread_uids(self, folder: MailboxFolder):
        validity, count = await self.examine_folder(folder, require_sticky=True)
        checked = await self._while_connected(self.client.uid_search("UNSEEN", charset=None))
        if checked.result != "OK" or not self.reader_identity_intact:
            raise IMAPMoveError("stale_source")
        return validity, search_uids(checked.lines, limit=count, error="stale_source")

    async def mark_folder_uids_seen(self, folder: MailboxFolder, validity: int, uids: set[int], confirmed: set[int], *, seen: bool = True):
        if not uids or not valid_uid(validity) or not all(map(valid_uid, uids)):
            raise IMAPMoveError("invalid_source_identity")
        selected = await self._while_connected(self.client.select(folder.quoted_name()))
        if selected.result != "OK":
            raise IMAPMoveError("source_not_read_write")
        check_move_selection(selected.lines, validity)
        revision = self.mailbox_epoch_revision
        ordered = sorted(uids)
        for offset in range(0, len(ordered), 300):
            batch = ordered[offset:offset+300]
            sequence = ",".join(map(str, batch))
            if self.mailbox_epoch_revision != revision:
                raise IMAPMoveError("stale_source")
            if not seen:
                current = await self._while_connected(self.client.uid_search("UID", sequence, charset=None))
                if (current.result != "OK" or self.mailbox_epoch_revision != revision or
                        search_uids(current.lines, limit=len(batch), error="stale_source") != set(batch)):
                    raise IMAPMoveError("stale_source")
            op = "+FLAGS.SILENT" if seen else "-FLAGS.SILENT"
            reply = await self._while_connected(self.client.uid("STORE", sequence, op, r"(\Seen)"))
            if reply.result != "OK" or self.mailbox_epoch_revision != revision:
                raise IMAPMoveError("imap_unavailable")
            checked = await self._while_connected(self.client.uid_search("UID", sequence, "SEEN" if seen else "UNSEEN", charset=None))
            if (checked.result != "OK" or self.mailbox_epoch_revision != revision or
                    search_uids(checked.lines, limit=len(batch), error="stale_source") != set(batch)):
                raise IMAPMoveError("stale_source")

            confirmed.update(batch)

    async def move_message(
        self, *, source_folder: str, source_uidvalidity: int, uid: int, destination_folder: str,
        include_sent: bool = False, expected_destination_uidvalidity: int | None = None,
    ) -> IMAPMoveResult:
        """Move one message without disturbing this client's selected mailbox.

        Sent requires explicit ``include_sent=True``. A supplied destination
        epoch must match both the pre-write EXAMINE and the server's receipt.
        ``IMAPMoveError.code == "move_uncertain"`` means the command may have
        changed the server; callers must not retry or roll back automatically.
        """
        if not valid_uid(uid) or not valid_uid(source_uidvalidity):
            raise IMAPMoveError("invalid_source_identity")
        if expected_destination_uidvalidity is not None and not valid_uid(expected_destination_uidvalidity):
            raise IMAPMoveError("stale_destination")
        if source_folder == destination_folder:
            raise IMAPMoveError("same_folder")

        session = IMAPClient(self.host, self.port, self.username, self.password, use_ssl=self.use_ssl)
        try:
            await session.connect(select_mailbox=False)
            return await session._move_message(
                source_folder, source_uidvalidity, uid, destination_folder,
                include_sent=include_sent, expected_destination_uidvalidity=expected_destination_uidvalidity,
            )
        except IMAPMoveError:
            raise
        except Exception as exc:
            raise IMAPMoveError("imap_unavailable") from exc
        finally:
            # Closing the transport directly is safe even with a pending MOVE.
            # IMAP CLOSE, unlike closing the transport, expunges deleted mail.
            await session.disconnect(logout=False)

    async def _move_message(
        self, source_folder: str, source_uidvalidity: int, uid: int, destination_folder: str,
        *, include_sent: bool = False, expected_destination_uidvalidity: int | None = None,
    ) -> IMAPMoveResult:
        client = self.client
        supports_move, rows = await self._discover_move_folder_rows()
        if not supports_move:
            raise IMAPMoveError("move_unsupported")

        source, target = listed_move_folders(rows, source_folder, destination_folder, include_sent=include_sent)
        source_wire, target_wire = source.quoted_name(), target.quoted_name()
        if expected_destination_uidvalidity is not None:
            destination, _ = await self.examine_move_folder(target, error="stale_destination")
            if destination != expected_destination_uidvalidity:
                raise IMAPMoveError("stale_destination")

        return await self._move_selected(source_wire, source_uidvalidity, uid, target_wire, expected_destination_uidvalidity)

    async def trash_message(self, location: dict) -> IMAPMoveResult:
        """A UID MOVE to the rediscovered server Trash, bound to the confirmed original."""
        folders = move_folder_listing(await self.move_folder_listing())
        source = listed_mailbox(folders, location["folder"])
        target = listed_trash(folders)
        if (source.quoted_name() != location["source_wire"] or source.kind == "trash"
                or source.quoted_name() == target.quoted_name()):
            raise IMAPMoveError("stale_source")
        if target.path != location["trash"] or target.quoted_name() != location["trash_wire"]:
            raise IMAPMoveError("stale_destination")
        validity, _ = await self.examine_move_folder(target, error="stale_destination")
        if validity != location["trash_epoch"]:
            raise IMAPMoveError("stale_destination")
        return await self._move_selected(source.quoted_name(), location["epoch"], location["uid"],
                                         target.quoted_name(), validity, digest=location.get("digest"))

    async def _move_selected(self, source_wire, source_uidvalidity, uid, target_wire,
                             expected_destination_uidvalidity, *, digest=None):
        client = self.client
        selected = await self._while_connected(client.select(source_wire))
        if selected.result != "OK":
            raise IMAPMoveError("source_not_read_write")
        check_move_selection(selected.lines, source_uidvalidity)

        revision = self.mailbox_epoch_revision
        if await self.search_move_uids({uid}) != {uid}:
            raise IMAPMoveError("stale_source")
        if digest and not await self._matches_trash_original(uid, digest):
            raise IMAPMoveError("stale_source")
        if revision != self.mailbox_epoch_revision:
            raise IMAPMoveError("stale_source")

        # Even a negative reply can accompany a partially completed MOVE.
        # aioimaplib's public move() sends sequence numbers, not UIDs; uid()
        # sends UID MOVE but does not enforce a timeout on that command.
        try:
            moved = await self._while_connected(asyncio.wait_for(
                client.uid("MOVE", str(uid), target_wire), timeout=client.timeout,
            ))
            if moved.result != "OK" or revision != self.mailbox_epoch_revision:
                raise IMAPMoveError("move_uncertain")
            result = confirmed_move(moved.lines, uid)
            if expected_destination_uidvalidity is not None and result.destination_uidvalidity != expected_destination_uidvalidity:
                raise IMAPMoveError("move_uncertain")
            return result
        except IMAPMoveError:
            raise
        except Exception as exc:
            code = "move_uncertain" if client.protocol.move_send_attempted else "imap_unavailable"
            raise IMAPMoveError(code) from exc

    async def _matches_trash_original(self, uid: int, digest: str) -> bool:
        # A group can include large attachments. Never buffer a full message
        # merely to verify its content-addressed archive identity.
        hasher = sha256()
        offset, size = 0, None
        while size is None or offset < size:
            limit = SECTION_CHUNK_BYTES if size is None else min(SECTION_CHUNK_BYTES, size - offset)
            lines = await self._fetch_section_lines(uid, f"(UID RFC822.SIZE BODY.PEEK[]<{offset}.{limit}>)",
                                                    limit, limit + 4096)
            if size is None:
                if len(lines) != 3:
                    return False
                sizes = re.findall(rb"\bRFC822\.SIZE ([0-9]{1,10})\b", lines[0] + b" " + lines[2], re.I)
                if len(sizes) != 1 or not 0 < int(sizes[0]) <= MAX_MESSAGE_SIZE:
                    return False
                size = int(sizes[0])
            chunk = section_literal(lines, uid, size, "", offset, min(limit, size-offset), limit)
            if chunk is None:
                return False
            hasher.update(chunk)
            offset += len(chunk)
        return hasher.hexdigest() == digest

    async def move_folder_listing(self) -> list[bytes]:
        """Get fresh authenticated move capability and uncollapsed LIST metadata."""
        supports_move, lines = await self._discover_move_folder_rows()
        if not supports_move:
            raise IMAPMoveError("move_unsupported")
        return lines

    async def examine_move_folder(self, folder: MailboxFolder, *, error: str = "stale_source") -> tuple[int, int]:
        """EXAMINE a listed mailbox and strictly read its persistent epoch and EXISTS count."""
        client = self.client
        if not client:
            raise IMAPMoveError("imap_unavailable")
        response = await self._while_connected(client.examine(folder.quoted_name()))
        if response.result != "OK":
            raise IMAPMoveError(error)
        client.protocol.state = aioimaplib.SELECTED
        return examine_identity(response.lines, error=error)

    async def search_move_uids(self, uids: set[int] | None = None, *, limit: int = 500) -> set[int]:
        """Return a strict UID SEARCH set from the currently examined or selected folder."""
        client = self.client
        if not client:
            raise IMAPMoveError("imap_unavailable")
        if uids is not None and (not uids or not all(map(valid_uid, uids))):
            raise IMAPMoveError("invalid_source_identity")
        args = ("ALL",) if uids is None else ("UID", ",".join(map(str, sorted(uids))))
        response = await self._while_connected(client.uid_search(*args, charset=None))
        if response.result != "OK":
            raise IMAPMoveError("imap_unavailable")
        result = search_uids(response.lines, limit=limit if uids is None else len(uids), error="stale_source")
        if uids is not None and not result <= uids:
            raise IMAPMoveError("stale_source")
        return result

    async def search_move_thread_candidates(self, identifiers: tuple[str, ...]) -> set[int]:
        """Find candidate UIDs in the current EXAMINE; HEADER SEARCH is not exact."""
        if not self.client:
            raise IMAPMoveError("imap_unavailable")
        if not 1 <= len(identifiers) <= MOVE_ID_BATCH or not all(map(searchable_move_id, identifiers)):
            raise IMAPMoveError("invalid_source_identity")
        criteria = []
        for item in identifiers:
            value = item.replace("\\", "\\\\").replace('"', '\\"')
            criteria.extend(f'HEADER {name} "{value}"' for name in ("Message-ID", "In-Reply-To", "References"))

        protocol = self.client.protocol
        guarded = isinstance(protocol, _FolderProtocol)
        if guarded:
            if protocol.section_budget is not None:
                raise IMAPMoveError("imap_unavailable")
            protocol.section_budget = _MOVE_SEARCH_WIRE_LIMIT
            protocol.section_literal_limit = protocol.section_lines = 0
        try:
            response = await self._while_connected(self.client.uid_search(
                *(["OR"] * (len(criteria) - 1) + criteria), charset=None,
            ))
        except BaseException:
            # Never resume an interrupted SEARCH without its wire limit.
            if guarded and protocol.transport is not None:
                protocol.transport.abort()
            raise
        finally:
            if guarded:
                protocol.section_budget = None
        if response.result != "OK":
            raise IMAPMoveError("imap_unavailable")
        return search_uids(response.lines, limit=MOVE_SEARCH_MATCH_LIMIT, error="stale_source")

    async def fetch_move_headers(self, uids: set[int]) -> list[FolderHeader]:
        """Fetch bounded metadata only, requiring exactly one complete literal per UID."""
        if not uids:
            return []
        if not self.client or len(uids) > 50 or not all(map(valid_uid, uids)):
            raise IMAPMoveError("imap_unavailable")
        uid_set = ",".join(map(str, sorted(uids)))
        response = await self._while_connected(self.client.uid("FETCH", uid_set, _MOVE_HEADERS))
        if response.result != "OK" or not response.lines:
            raise IMAPMoveError("imap_unavailable")
        return _parse_move_headers(response.lines[:-1], uids)

    async def folder_unread_counts(self, folders: list[MailboxFolder]) -> dict[str, int]:
        """Read unread counts without selecting folders or changing flags."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        counts = {}
        for folder in folders:
            if not folder.selectable:
                continue
            response = await self._while_connected(self.client.status(folder.quoted_name(), "(UNSEEN)"))
            if response.result != "OK":
                continue
            for line in response.lines:
                match = _STATUS_UNSEEN.search(line)
                if match:
                    counts[folder.path] = int(match[1])
                    break
        return counts

    async def _examine_folder_lines(self, folder: MailboxFolder) -> list[bytes]:
        self._reader_epoch_revision = None
        protocol = getattr(self.client, "protocol", None)
        if isinstance(protocol, _FolderProtocol):
            protocol.archive_count = None
            protocol.archive_invalidated = False
        page = self._reader_page_identity
        if page is not None and page.wire_key == mailbox_wire_key(folder):
            # Counts may reselect the source after reading its page. Do not
            # restore the original evidence unless the new EXAMINE agrees.
            self._reader_page_identity = None
        else:
            page = None
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        mailbox = folder.quoted_name()
        if self.archive_resync == "condstore":
            response = await self._while_connected(self.client.examine(mailbox + " (CONDSTORE)"))
            if response.result != "OK":
                self.archive_resync = None
                response = await self._while_connected(self.client.examine(mailbox))
        else:
            response = await self._while_connected(self.client.examine(mailbox))
        if response.result == "NO":
            raise IMAPFolderUnavailable("IMAP EXAMINE declined")
        if response.result != "OK":
            raise ConnectionError("IMAP EXAMINE failed")
        # aioimaplib 1.1 exposes EXAMINE as a simple command and does not advance
        # its local state; the server has already selected the folder read-only.
        self.client.protocol.state = aioimaplib.SELECTED
        if page is not None:
            try:
                validity, _ = examine_identity(response.lines, error="stale_source")
            except IMAPMoveError:
                pass
            else:
                if validity == page.uid_validity:
                    self._reader_page_identity = page
        return response.lines

    async def examine_folder(self, folder: MailboxFolder, *, require_sticky: bool = False) -> tuple[int, int]:
        """Select a server-listed folder in IMAP read-only mode."""
        self.archive_checkpoint = None
        revision = self.mailbox_epoch_revision if require_sticky else None
        lines = await self._examine_folder_lines(folder)
        next_uid = re.search(rb"\[UIDNEXT ([1-9][0-9]*)\]", b"\n".join(lines), re.I)
        self.last_examine_uidnext = int(next_uid[1]) if next_uid else None
        if require_sticky:
            try:
                identity = examine_identity(lines, error="stale_source")
            except IMAPMoveError as exc:
                raise IMAPReaderMetadataUnavailable("No exact reader epoch") from exc
            self._reader_epoch_revision = revision
            if not self.reader_identity_intact:
                raise IMAPReaderMetadataUnavailable("Reader epoch could not be tracked")
            return identity
        identity = self._browse_examine_identity(lines)
        protocol = getattr(self.client, "protocol", None)
        if isinstance(protocol, _FolderProtocol):
            # Keep the existing browse fallback, but do not reuse cached UIDs
            # unless the server supplied one exact, persistent mailbox epoch.
            try:
                if examine_identity(lines, error="stale_source") == identity:
                    protocol.archive_count = identity[1]
                    if self.archive_resync and self.archive_selection_intact:
                        self.archive_checkpoint = _checkpoint(lines[:-1], identity[1])
            except IMAPMoveError:
                pass
        return identity

    @staticmethod
    def _browse_examine_identity(lines: list[bytes]) -> tuple[int, int]:
        raw = b"\n".join(lines)
        validity = re.search(rb"\[UIDVALIDITY (\d+)\]", raw, re.I)
        exists = re.search(rb"^(\d+) EXISTS\b", raw, re.I | re.M)
        if not validity or not exists:
            raise ConnectionError("Incomplete IMAP EXAMINE response")
        return int(validity[1]), int(exists[1])

    async def examine_folder_with_reader_identity(self, folder: MailboxFolder) -> tuple[int, int]:
        """Check sticky UIDVALIDITY from the same EXAMINE used for ordinary paging."""
        revision = self.mailbox_epoch_revision
        self._reader_page_identity = None
        lines = await self._examine_folder_lines(folder)
        validity, total = self._browse_examine_identity(lines)
        try:
            if revision is not None and examine_identity(lines, error="stale_source") == (validity, total):
                self._reader_page_identity = _ReaderPageIdentity(mailbox_wire_key(folder), validity, revision)
        except IMAPMoveError:
            pass
        return validity, total

    async def examine_reader_folder(self, folder: MailboxFolder) -> tuple[int, int]:
        return await self.examine_folder(folder, require_sticky=True)

    async def browse_folder_headers(self, total: int, offset: int = 0):
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        if not total or offset >= total:
            return []
        end = max(1, total - offset)
        span = f"{max(1, end - FOLDER_WINDOW + 1)}:{end}"
        response = await self._while_connected(self.client.fetch(span, _THREAD_HEADERS))
        if response.result != "OK":
            raise ConnectionError("IMAP header FETCH failed")
        return await _decode_headers(response.lines[:-1])

    async def browse_received_headers(self, total: int, offset: int = 0) -> list[FolderHeader]:
        """Page the read-only folder by INTERNALDATE, then descending UID."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        if offset < 0 or total < 0:
            raise ValueError("Negative IMAP folder size or offset")
        if offset >= total:
            return []
        protocol = self.client.protocol
        if (not isinstance(protocol, _FolderProtocol) or protocol.state != aioimaplib.SELECTED
                or self._connection_lost.is_set()):
            raise IMAPReceiptOrderUnavailable("Receipt paging requires an examined folder session")
        if total > _RECEIPT_SORT_LIMIT:
            raise IMAPReceiptOrderFallback("IMAP folder exceeds the receipt-order limit")

        async with asyncio.timeout(_RECEIPT_TIMEOUT_SECONDS):
            if total <= FOLDER_WINDOW:
                headers, valid_dates = await self._receipt_sequence_headers(range(1, total + 1))
                if not valid_dates:
                    raise IMAPReceiptOrderFallback("IMAP receipt dates are unavailable", scanned=len(headers))
            else:
                ranked_page = await self._sort_received_headers(total, offset)
                if ranked_page is not None:
                    return ranked_page
                if total > _RECEIPT_SCAN_LIMIT:
                    raise IMAPReceiptOrderFallback("IMAP SORT is unavailable for this folder size")

                # Freeze bounded membership by UID before scanning so an
                # EXPUNGE cannot silently shift subsequent sequence windows.
                members = sorted(await self._receipt_members(total))
                headers = []
                dates_complete = True
                for start in range(0, total, FOLDER_WINDOW):
                    batch, valid_dates = await self._receipt_uid_headers(members[start:start + FOLDER_WINDOW])
                    headers.extend(batch)
                    dates_complete &= valid_dates
                if not dates_complete:
                    # SORT and the bounded scan must agree on one order.
                    raise IMAPReceiptOrderFallback("IMAP receipt dates are unavailable", scanned=len(headers))
            ranked = sorted(headers, key=_receipt_key, reverse=True)
            return ReceiptHeaders(ranked[offset:offset + FOLDER_WINDOW], headers)

    async def browse_server_headers(self, total: int, offset: int = 0) -> list[FolderHeader]:
        """Use the original sequence window with bounded exact FETCH validation."""
        if not self.client or self._connection_lost.is_set():
            raise ConnectionError("IMAP connection lost")
        if offset < 0 or total < 0:
            raise ValueError("Negative IMAP folder size or offset")
        if offset >= total:
            return []
        protocol = self.client.protocol
        if not isinstance(protocol, _FolderProtocol) or protocol.state != aioimaplib.SELECTED:
            raise ConnectionError("Server paging requires an examined folder session")
        end = total - offset
        async with asyncio.timeout(_RECEIPT_TIMEOUT_SECONDS):
            headers, _ = await self._receipt_sequence_headers(range(max(1, end - FOLDER_WINDOW + 1), end + 1))
        return headers

    async def _receipt_sequence_headers(self, sequences: range) -> tuple[list[FolderHeader], bool]:
        response = await self._bounded_folder_response(
            lambda: self.client.fetch(f"{sequences.start}:{sequences.stop - 1}", _THREAD_HEADERS),
            _HEADER_LIMIT, _RECEIPT_HEADER_WIRE_LIMIT, line_limit=_RECEIPT_HEADER_LINE_LIMIT,
        )
        return await run_mail_work(_receipt_headers, response, sequences)

    async def _received_uid_order(self, total: int) -> list[int] | None:
        protocol = self.client.protocol
        capabilities = await self._bounded_folder_response(
            lambda: protocol.execute(aioimaplib.Command("CAPABILITY", protocol.new_tag(), loop=protocol.loop)),
            0, 8192, line_limit=16,
        )
        if capabilities.result != "OK":
            raise IMAPReceiptOrderUnavailable("Authenticated IMAP CAPABILITY failed")
        try:
            tokens = authenticated_capabilities(capabilities.lines)
        except IMAPMoveError as exc:
            raise IMAPReceiptOrderUnavailable("Invalid authenticated IMAP capabilities") from exc
        # SORT=DISPLAY (RFC 5957) includes base SORT. Do not mistake
        # unrelated capabilities with a SORT prefix for either known token.
        if not tokens & {"SORT", "SORT=DISPLAY"}:
            return None

        wire_limit = 11 * total + 4096
        # aioimaplib 1.1 has a SORT command registry entry, but its public
        # uid()/simple_command() methods do not expose it.
        response = await self._bounded_folder_response(
            lambda: protocol.execute(aioimaplib.Command(
                "SORT", protocol.new_tag(), "(ARRIVAL)", "US-ASCII", "ALL", prefix="UID", loop=protocol.loop,
            )),
            0, wire_limit, line_limit=64,
        )
        if response.result in {"NO", "BAD"} and len(response.lines) == 1:
            reason = bytes(response.lines[0]).lstrip().upper()
            if re.match(rb"^\[BADCHARSET(?: |\])", reason) or (reason and not reason.startswith(b"[")):
                return None
        ranked = await run_mail_work(_receipt_uid_list, response, total)
        if set(ranked) != set(await self._receipt_members(total)):
            raise IMAPReceiptOrderUnavailable("IMAP SORT membership does not match the folder")

        # RFC 5256: equal ARRIVALs sort by ascending sequence (= UID).
        # Reverse the result, not the ARRIVAL keyword, to reverse both keys
        # before taking the page (including a tie across a page boundary).
        ranked.reverse()
        return ranked

    async def _sort_received_headers(self, total: int, offset: int) -> list[FolderHeader] | None:
        ranked = await self._received_uid_order(total)
        if ranked is None:
            return None
        page = ranked[offset:offset + FOLDER_WINDOW]
        headers, all_internal_dates = await self._receipt_uid_headers(page)
        ordered = sorted(headers, key=_receipt_key, reverse=True)
        if not all_internal_dates or [header.uid for header in ordered] != page:
            # Sorting with Date here (or switching to a scan) may move a
            # message across an already displayed boundary.
            raise IMAPReceiptOrderFallback("IMAP receipt order is inconsistent", scanned=len(headers))
        other_uids = None
        if total <= _RECEIPT_SCAN_LIMIT:
            # Counts can fill the rest by UID without rereading the displayed
            # page, even when that page does not match a sequence window.
            other_uids = tuple(sorted(ranked[:offset] + ranked[offset + len(page):]))
        return ReceiptHeaders(ordered, other_uids=other_uids)

    async def unread_source_windows(self, total: int, offset: int, order: str):
        """Locate unread UIDs first, then load their normal source windows for grouping."""
        if not total:
            return [], set(), 0, order
        async def search(uid):
            method = self.client.uid_search if uid else self.client.search
            reply = await self._bounded_folder_response(
                # Match STATUS UNSEEN and the scanner, which include unexpunged mail.
                lambda: method("UNSEEN", charset=None),
                0, 11 * min(total, _RECEIPT_SORT_LIMIT) + 4096, line_limit=64,
            )
            if reply.result != "OK":
                raise IMAPReceiptOrderUnavailable("Unread search failed")
            try:
                return search_uids(reply.lines, limit=min(total, _RECEIPT_SORT_LIMIT), error="stale_source")
            except IMAPMoveError as exc:
                raise IMAPReceiptOrderUnavailable("Invalid unread search result") from exc

        unseen = await search(True)
        if offset >= len(unseen):
            return [], set(), len(unseen), order
        if total <= FOLDER_WINDOW:
            # One complete source window, regardless of filter or requested order.
            headers, dates = await self._receipt_sequence_headers(range(1, total + 1))
            candidates = sorted((h for h in headers if h.uid in unseen), key=_receipt_key
                                if order == "received" and dates else lambda h: h.uid, reverse=True)
            selected = {h.uid for h in candidates[offset:]}
            if len(candidates) != len(unseen) or any(not h.unread for h in candidates):
                raise IMAPReceiptOrderUnavailable("Unread results changed while paging")
            return [headers], selected, len(unseen), order if dates else "server"

        # SORT (ARRIVAL) yields the same windows as normal receipt-order paging.
        ranked = await self._received_uid_order(total) if order == "received" and total <= _RECEIPT_SORT_LIMIT else None
        if ranked is not None:
            positions = [(i, uid) for i, uid in enumerate(ranked) if uid in unseen]
            if len(positions) != len(unseen):
                raise IMAPReceiptOrderUnavailable("Unread UIDs no longer in the selected mailbox")
        else:
            order = "server"
            # Sequence and UID ordering agree. Verify each paired UID against the
            # actual FETCH before presenting it; an intervening EXPUNGE is possible.
            sequences = await search(False)
            if len(sequences) != len(unseen) or not all(1 <= i <= total for i in sequences):
                raise IMAPReceiptOrderUnavailable("Unread positions changed while paging")
            positions = [(total - seq, uid) for seq, uid in
                         zip(sorted(sequences, reverse=True), sorted(unseen, reverse=True), strict=True)]

        by_window = {}
        selected = set()
        for index, uid in positions[offset:]:
            start = index // FOLDER_WINDOW * FOLDER_WINDOW
            # Bound metadata fetched for a sparse unread page to the existing
            # header-scan budget. The cursor advances by unread UIDs consumed.
            if start not in by_window and (len(by_window) >= _RECEIPT_SCAN_LIMIT // FOLDER_WINDOW
                                           or len(selected) >= FOLDER_WINDOW):
                break
            by_window.setdefault(start, []).append((index - start, uid))
            selected.add(uid)
        windows = []
        for start, targets in by_window.items():
            if ranked is None:
                rows = await self.browse_server_headers(total, start)
                ordered = sorted(rows, key=lambda h: h.uid, reverse=True)
            else:
                uids = ranked[start:start + FOLDER_WINDOW]
                rows, dates = await self._receipt_uid_headers(uids)
                ordered = sorted(rows, key=_receipt_key, reverse=True)
                if not dates or [h.uid for h in ordered] != uids:
                    raise IMAPReceiptOrderUnavailable("Unread window changed order")
            if any(i >= len(ordered) or ordered[i].uid != uid or not ordered[i].unread for i, uid in targets):
                raise IMAPReceiptOrderUnavailable("Unread results changed while fetching")
            windows.append(rows)
        return windows, selected, len(unseen), order

    async def _receipt_members(self, total: int) -> list[int]:
        response = await self._bounded_folder_response(
            lambda: self.client.uid_search("ALL", charset=None), 0, 11 * total + 4096, line_limit=64,
        )
        return await run_mail_work(_receipt_uid_list, response, total)

    async def _receipt_uid_headers(self, uids: list[int]) -> tuple[list[FolderHeader], bool]:
        response = await self._bounded_folder_response(
            lambda: self.client.uid("FETCH", ",".join(map(str, sorted(uids))), _THREAD_HEADERS),
            _HEADER_LIMIT, _RECEIPT_HEADER_WIRE_LIMIT, line_limit=_RECEIPT_HEADER_LINE_LIMIT,
        )
        return await run_mail_work(_receipt_headers, response, set(uids))

    async def browse_folder_uid_headers(self, uids: list[int]) -> list[FolderHeader]:
        """Fetch a bounded set of known UIDs without changing the selection."""
        if not uids or len(uids) > FOLDER_WINDOW or not all(map(valid_uid, uids)) or len(set(uids)) != len(uids):
            raise ValueError("Invalid bounded header UID set")
        headers, _ = await self._receipt_uid_headers(uids)
        return headers

    async def browse_attachment_uids(self, uids: set[int]) -> set[int]:
        """One metadata-only request per visible batch, scoped to the current EXAMINE."""
        if not uids or not all(map(valid_uid, uids)):
            return set()
        revision = self.mailbox_epoch_revision
        found = set()
        ordered = sorted(uids)
        for offset in range(0, len(ordered), FOLDER_WINDOW):
            batch = ordered[offset:offset + FOLDER_WINDOW]
            response = await self._bounded_folder_response(
                lambda: self.client.uid("FETCH", ",".join(map(str, batch)), "(UID RFC822.SIZE BODYSTRUCTURE)"),
                8192, STRUCTURE_LIMIT * len(batch) + 4096, line_limit=193 * len(batch) + 16,
                timeout=6,
            )
            if revision != self.mailbox_epoch_revision:
                return set()
            if response.result == "OK":
                found.update(attachment_structure_uids(response.lines[:-1], set(batch)))
        return found

    async def browse_reader_headers(self, uids: set[int]) -> list[dict]:
        """Read only bounded grouping/display metadata for observed UID candidates."""
        if not self.reader_identity_intact:
            raise IMAPReaderMetadataUnavailable("Reader epoch could not be tracked")
        if not uids or len(uids) > FOLDER_WINDOW or not all(map(valid_uid, uids)):
            raise IMAPReaderMetadataUnavailable("Invalid reader header UID set")
        try:
            response = await self._bounded_folder_response(
                lambda: self.client.uid("FETCH", ",".join(map(str, sorted(uids))), _READER_HEADERS),
                _HEADER_LIMIT, _RECEIPT_HEADER_WIRE_LIMIT, line_limit=_RECEIPT_HEADER_LINE_LIMIT,
            )
            if not self.reader_identity_intact:
                raise IMAPReaderMetadataUnavailable("Reader epoch changed during header FETCH")
            headers, _ = await run_mail_work(partial(_receipt_headers, reader=True), response, set(uids))
            if not self.reader_identity_intact or self._connection_lost.is_set():
                raise IMAPReaderMetadataUnavailable("Reader epoch changed during header decoding")
        except (OSError, aioimaplib.AioImapException, ValueError) as exc:
            raise IMAPReaderMetadataUnavailable("Cannot verify reader headers") from exc
        return headers

    async def peek_reader_message(self, uid: int) -> dict | None:
        """Read exactly one UID and reuse the ordinary MIME presentation."""
        if not valid_uid(uid) or not self.reader_identity_intact:
            return None
        response = await self._bounded_folder_response(
            lambda: self.client.uid(
                "FETCH", str(uid), f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)",
            ),
            BODY_LIMIT, BODY_LIMIT + 8192, line_limit=16, timeout=_SECTION_COMMAND_TIMEOUT_SECONDS,
        )
        if response.result != "OK":
            raise ConnectionError("IMAP message FETCH failed")
        if not self.reader_identity_intact or not response.lines or _EPOCH_RESPONSE_CODE.match(response.lines[-1]):
            return None
        lines = list(response.lines[:-1])
        # Ignore unsolicited FLAGS outside the literal triplet only. Epoch
        # changes and any other unexpected metadata make this response unsafe.
        while lines and _FLAGS_UPDATE.fullmatch(lines[0]):
            lines.pop(0)
        while lines and _FLAGS_UPDATE.fullmatch(lines[-1]):
            lines.pop()
        if len(lines) != 3:
            return None
        message = await run_mail_work(parse_exact_reader_message, lines, uid)
        return message if self.reader_identity_intact and not self._connection_lost.is_set() else None

    async def browse_folder_messages(self, uids: set[int]):
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        uid_set = ",".join(map(str, sorted(uids)))
        response = await self._while_connected(self.client.uid(
            "FETCH", uid_set, f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)",
        ))
        if response.result != "OK":
            raise ConnectionError("IMAP message FETCH failed")
        # A cancelled decode must not mutate the budget of a later request.
        async with self._image_budget_lock:
            budget = ImageBudget(self.image_budget.remaining)
            messages = await run_mail_work(partial(parse_folder_messages, budget=budget),
                                           response.lines[:-1], set(uids))
            self.image_budget.remaining = budget.remaining
            return messages

    async def fetch_bounded_folder_message(self, uid: int) -> bytes | None:
        """Re-read one complete bounded PEEK literal from the EXAMINEd folder."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        if type(uid) is not int or not 0 < uid <= 4_294_967_295:
            return None
        response = await self._while_connected(self.client.uid(
            "FETCH", str(uid), f"(UID RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)",
        ))
        if response.result != "OK":
            raise ConnectionError("IMAP message FETCH failed")
        return complete_folder_message(response.lines[:-1], uid)

    async def fetch_live_attachment_original(self, uid: int, size: int, prefix_sha256: str | None) -> bytes | None:
        """Reconfirm a large message's exact preview before allowing a larger PEEK."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        if not valid_uid(uid) or type(size) is not int or not 0 < size <= MAX_ORIGINAL_BYTES:
            return None

        async def peek(limit: int):
            response = await self._while_connected(self.client.uid(
                "FETCH", str(uid), f"(UID RFC822.SIZE BODY.PEEK[]<0.{limit}>)",
            ))
            if response.result != "OK":
                raise ConnectionError("IMAP attachment FETCH failed")
            # One FETCH metadata prefix, one literal, and the matching suffix.
            # Reject unsolicited/ambiguous/malformed extra response rows.
            lines = response.lines[:-1]
            if len(lines) != 3:
                return None
            return bounded_folder_literal(lines, uid, limit, expected_size=size)

        if size > BODY_LIMIT:
            if prefix_sha256 is None or not is_original_sha256(prefix_sha256):
                return None
            prefix = await peek(BODY_LIMIT)
            if prefix is None or sha256(prefix).hexdigest() != prefix_sha256:
                return None
        elif prefix_sha256 is not None:
            return None
        return await peek(size)

    async def _fetch_section_lines(self, uid: int, attributes: str, literal_limit: int, wire_limit: int):
        response = await self._bounded_folder_response(
            lambda: self.client.uid("FETCH", str(uid), attributes), literal_limit, wire_limit,
            timeout=_SECTION_COMMAND_TIMEOUT_SECONDS,
        )
        return response.lines[:-1] if response.result == "OK" else ()

    async def _bounded_folder_response(
        self, operation, literal_limit: int, wire_limit: int, *, line_limit: int = 100, timeout: int | None = None,
    ):
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        protocol = getattr(self.client, "protocol", None)
        guarded = isinstance(protocol, _FolderProtocol)
        if guarded:
            if protocol.section_budget is not None:
                raise ConnectionError("Concurrent bounded commands on one IMAP session")
            protocol.section_budget = wire_limit
            protocol.section_literal_limit = literal_limit
            protocol.section_lines = 0
            protocol.section_line_limit = line_limit
        try:
            # Section reads use their own wall-clock timer; receipt paging
            # applies one deadline to the whole command chain.
            async with asyncio.timeout(timeout):
                return await self._while_connected(operation())
        except BaseException:
            # A cancelled command can still be on the wire. Do not resume parsing
            # that reply without its limits or send LOGOUT while it is pending.
            if guarded and protocol.transport is not None:
                protocol.transport.abort()
            raise
        finally:
            if guarded:
                protocol.section_budget = None

    async def fetch_large_attachment_prefix(self, uid: int, size: int, prefix_sha256: str) -> bool:
        if (
            not valid_uid(uid) or type(size) is not int or not MAX_ORIGINAL_BYTES < size <= MAX_MESSAGE_SIZE
            or not isinstance(prefix_sha256, str) or not is_original_sha256(prefix_sha256)
        ):
            return False
        lines = await self._fetch_section_lines(
            uid, f"(UID RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)", BODY_LIMIT, BODY_LIMIT + 4096,
        )
        prefix = section_literal(lines, uid, size, "", 0, BODY_LIMIT, BODY_LIMIT)
        return prefix is not None and sha256(prefix).hexdigest() == prefix_sha256

    async def fetch_large_attachment_structure(self, uid: int, size: int):
        if not valid_uid(uid) or type(size) is not int or not MAX_ORIGINAL_BYTES < size <= MAX_MESSAGE_SIZE:
            return None
        lines = await self._fetch_section_lines(uid, "(UID RFC822.SIZE BODYSTRUCTURE)", 8192, STRUCTURE_LIMIT + 4096)
        return parse_body_structure(lines, uid, size)

    async def fetch_large_attachment_header(self, uid: int, size: int, section: str, *, top_level: bool):
        if (
            not valid_uid(uid) or type(size) is not int or not MAX_ORIGINAL_BYTES < size <= MAX_MESSAGE_SIZE
            or not SECTION.fullmatch(section) or (top_level and section != "1")
        ):
            return None
        header = "HEADER" if top_level else section + ".MIME"
        lines = await self._fetch_section_lines(
            uid, f"(UID RFC822.SIZE BODY.PEEK[{header}]<0.{SECTION_HEADER_LIMIT}>)",
            SECTION_HEADER_LIMIT, SECTION_HEADER_LIMIT + 4096,
        )
        return section_literal(lines, uid, size, header, 0, None, SECTION_HEADER_LIMIT)

    async def fetch_large_attachment_chunk(self, uid: int, size: int, section: str, offset: int, count: int, *, final: bool):
        """Read one range; ask for one extra byte at EOF to prove exact section length."""
        limit = count + int(final)
        if (
            not valid_uid(uid) or type(size) is not int or not MAX_ORIGINAL_BYTES < size <= MAX_MESSAGE_SIZE
            or not SECTION.fullmatch(section) or not 0 <= offset < offset + count <= size
            or limit > SECTION_CHUNK_BYTES
        ):
            return None
        lines = await self._fetch_section_lines(
            uid, f"(UID RFC822.SIZE BODY.PEEK[{section}]<{offset}.{limit}>)", limit, limit + 4096,
        )
        return section_literal(lines, uid, size, section, offset, count, limit)

    @property
    def archive_selection_changed(self) -> bool:
        """A change during the read invalidates even a full header scan."""
        protocol = getattr(self.client, "protocol", None)
        return self._connection_lost.is_set() or (isinstance(protocol, _FolderProtocol) and protocol.archive_invalidated)

    @property
    def archive_selection_intact(self) -> bool:
        protocol = getattr(self.client, "protocol", None)
        return (isinstance(protocol, _FolderProtocol) and protocol.archive_count is not None
                and not self.archive_selection_changed)

    async def enable_archive_changes(self):
        """Negotiate only on the dedicated archive connection, after LOGIN."""
        self.archive_resync = None
        protocol = self.client.protocol
        caps = await self._bounded_folder_response(
            lambda: protocol.execute(aioimaplib.Command("CAPABILITY", protocol.new_tag(), loop=protocol.loop)),
            0, 8192, line_limit=16, timeout=15,
        )
        if caps.result != "OK":
            return
        try:
            tokens = authenticated_capabilities(caps.lines)
        except IMAPMoveError:
            return
        if {"QRESYNC", "ENABLE"} <= tokens:
            reply = await self._bounded_folder_response(
                lambda: protocol.execute(aioimaplib.Command("ENABLE", protocol.new_tag(), "QRESYNC",
                                                           loop=protocol.loop)),
                0, 4096, line_limit=8, timeout=15,
            )
            if (reply.result == "OK" and len(reply.lines) == 2
                    and reply.lines[0].upper() in (b"ENABLED QRESYNC", b"ENABLED CONDSTORE QRESYNC",
                                                   b"ENABLED QRESYNC CONDSTORE")):
                self.archive_resync = "qresync"
                return
        if "CONDSTORE" in tokens:
            self.archive_resync = "condstore"

    async def archive_delta(self, previous_modseq: int):
        """Return bounded untagged changes only. Never request bodies or mark mail seen."""
        if not self.archive_resync or not self.archive_selection_intact:
            raise ConnectionError("Archive selection unavailable")
        protocol = self.client.protocol
        protocol.expect_earlier = self.archive_resync == "qresync"
        suffix = " VANISHED" if protocol.expect_earlier else ""
        try:
            reply = await self._bounded_folder_response(
                lambda: self.client.uid("FETCH", "1:*", f"(UID FLAGS MODSEQ) (CHANGEDSINCE {previous_modseq}{suffix})"),
                0, 4 * 1024 * 1024, line_limit=50032, timeout=20,
            )
        finally:
            protocol.expect_earlier = False
        if reply.result != "OK" or not reply.lines or not self.archive_selection_intact:
            raise ConnectionError("IMAP changes unavailable")
        return reply.lines[:-1]

    async def archive_uid_flags(self, total: int) -> dict[int, bool]:
        """Read the selected folder's exact UID -> unread map without any header literals."""
        error = "Incomplete or inconsistent archive flag scan"
        if not self.archive_selection_intact or self.client.protocol.archive_count != total:
            raise IMAPReceiptOrderUnavailable(error)
        unread = {}
        last_uid = 0
        for start in range(1, total + 1, 500):
            stop = min(start + 499, total)
            size = stop - start + 1
            reply = await self._bounded_folder_response(
                lambda: self.client.fetch(f"{start}:{stop}", "(UID FLAGS)"),
                0, size * 2048 + 4096, line_limit=size + 16, timeout=_RECEIPT_TIMEOUT_SECONDS,
            )
            if reply.result != "OK" or len(reply.lines) != size + 1 or not self.archive_selection_intact:
                raise IMAPReceiptOrderUnavailable(error)
            # FETCH rows may arrive out of order. Require one per sequence and
            # strictly increasing UIDs in mailbox order, including across batches.
            rows = {}
            for offset in range(0, size, _FLAG_CHUNK):
                lines = reply.lines[offset:min(offset + _FLAG_CHUNK, size)]
                if size <= FOLDER_WINDOW:
                    rows.update(_flag_rows(lines, start, stop))
                else:
                    rows.update(await run_mail_work(_flag_rows, lines, start, stop))
                    if not self.archive_selection_intact:
                        raise IMAPReceiptOrderUnavailable(error)
            # Duplicate sequences in different chunks also invalidate the scan.
            if len(rows) != size:
                raise IMAPReceiptOrderUnavailable(error)
            for seq in range(start, stop + 1):
                uid, is_unread = rows[seq]
                if uid <= last_uid:
                    raise IMAPReceiptOrderUnavailable(error)
                unread[uid] = is_unread
                last_uid = uid
        return unread

    async def all_folder_headers(self, total: int):
        """Read headers for every message in the currently EXAMINEd folder."""
        if not self.client or not total:
            return []
        headers = {}
        for start in range(1, total + 1, 500):
            response = await self._while_connected(self.client.fetch(f"{start}:{min(start + 499, total)}", _THREAD_HEADERS))
            if response.result != "OK":
                raise ConnectionError("IMAP header FETCH failed")
            decoded = await _decode_headers(response.lines[:-1])
            if self.archive_selection_changed:
                raise ConnectionError("Archive selection changed during header decoding")
            headers.update((header.uid, header) for header in decoded)
        return list(headers.values())

    async def fetch_folder_messages_full(self, uids: set[int]):
        """Fetch complete RFC822 messages without changing IMAP flags."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        uid_set = ",".join(map(str, sorted(uids)))
        response = await self._while_connected(self.client.uid(
            "FETCH", uid_set, "(UID FLAGS INTERNALDATE BODY.PEEK[])",
        ))
        if response.result != "OK":
            raise ConnectionError("IMAP full message FETCH failed")
        parsed = []
        for uid, _, raw in _fetch_literals(response.lines[:-1]):
            if uid in uids:
                parsed.append((uid, raw))
        return parsed

    async def find_thread_headers(self, identifiers: tuple[str, ...]):
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")
        criteria = []
        for item in identifiers:
            if not item.isascii() or not re.fullmatch(r"<[^\s<>\x00-\x1f\x7f]{1,240}>", item):
                continue
            value = item.replace("\\", "\\\\").replace('"', '\\"')
            criteria.extend(f'HEADER {name} "{value}"' for name in ("Message-ID", "In-Reply-To", "References"))
        if not criteria:
            return [], True

        response = await self._while_connected(self.client.uid_search(
            *(["OR"] * (len(criteria) - 1) + criteria), charset=None,
        ))
        if response.result != "OK":
            raise ConnectionError("IMAP thread SEARCH failed")
        uids = sorted({
            int(uid) for line in response.lines[:-1] for uid in line.split()
            if uid.isdigit() and len(uid) <= 10 and 0 < int(uid) <= 4_294_967_295
        }, reverse=True)
        limit = 30
        if not uids:
            return [], False
        response = await self._while_connected(self.client.uid(
            "FETCH", ",".join(map(str, uids[:limit])), _THREAD_HEADERS,
        ))
        if response.result != "OK":
            raise ConnectionError("IMAP thread header FETCH failed")
        return await _decode_headers(response.lines[:-1]), len(uids) > limit

    async def movement_headers(self, terms):
        """Find candidate subjects in the selected folder; callers verify exact keys."""
        terms = sorted(set(terms))
        limited = len(terms) > 12
        criteria = [f'SUBJECT "{t}"' for t in terms[:12] if re.fullmatch(r"[0-9./-]{1,40}", t)]
        if not criteria:
            return [], True
        return await self._candidate_headers(criteria, limited)

    async def sender_headers(self, addresses):
        addresses = sorted(set(addresses))
        criteria = []
        for address in addresses[:8]:
            if address.isascii() and re.fullmatch(r"[\x21-\x7e]{1,254}", address):
                escaped = address.replace("\\", "\\\\").replace('"', '\\"')
                criteria.append(f'FROM "{escaped}"')
        if not criteria:
            return [], True
        return await self._candidate_headers(criteria, len(criteria) < len(addresses))

    async def _candidate_headers(self, criteria, limited):
        result = await self._while_connected(self.client.uid_search(
            *(["OR"] * (len(criteria) - 1) + criteria), charset=None))
        if result.result != "OK":
            raise ConnectionError("IMAP subject search failed")
        uids = sorted({int(t) for row in result.lines[:-1] for t in row.split()
                       if t.isdigit() and len(t) <= 10}, reverse=True)
        if not uids:
            return [], limited
        result = await self._while_connected(self.client.uid(
            "FETCH", ",".join(map(str, uids[:200])), _THREAD_HEADERS))
        if result.result != "OK":
            raise ConnectionError("IMAP subject headers unavailable")
        return await _decode_headers(result.lines[:-1]), limited or len(uids) > 200

    async def _while_connected(self, operation):
        running = asyncio.ensure_future(operation)
        if self._connection_lost.is_set():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            raise ConnectionError("IMAP connection lost")
        lost = asyncio.create_task(self._connection_lost.wait())
        try:
            done, _ = await asyncio.wait({running, lost}, return_when=asyncio.FIRST_COMPLETED)
            if lost in done or self._connection_lost.is_set():
                raise ConnectionError("IMAP connection lost")
            return running.result()
        finally:
            for task in (running, lost):
                if not task.done():
                    task.cancel()
            await asyncio.gather(running, lost, return_exceptions=True)

    async def disconnect(self, *, logout: bool = True) -> None:
        """Disconnect from IMAP server."""
        client, self.client = self.client, None
        self._selected = False
        if client is None:
            return
        if isinstance(client, _FolderIMAP4):
            client.connection_task.cancel()
            await asyncio.gather(client.connection_task, return_exceptions=True)
        transport = client.protocol.transport
        try:
            if logout and not self._connection_lost.is_set() and transport and not transport.is_closing():
                await asyncio.wait_for(client.logout(), timeout=5)
        except Exception:
            logger.debug("IMAP logout did not complete", exc_info=True)
        finally:
            if transport:
                if logout:
                    transport.close()
                else:
                    transport.abort()
            # aioimaplib keeps an IDLE renewal timer and protocol tasks.
            if client._idle_waiter is not None:
                client._idle_waiter.cancel()
            tasks = tuple(client.tasks | client.protocol.tasks) if isinstance(client, _FolderIMAP4) else tuple(client.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Disconnected from IMAP server")

    async def fetch_new_messages(self) -> List[Dict[str, Any]]:
        """Fetch all unseen messages from the mailbox."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")

        # Search for unseen messages
        response = await self._while_connected(self.client.search("UNSEEN"))
        if response.result != "OK":
            raise ConnectionError("IMAP SEARCH failed")

        message_ids = response.lines[0].decode().split()
        if not message_ids:
            return []

        messages = []
        for msg_id in message_ids:
            try:
                msg_data = await self.fetch_message(msg_id)
                if msg_data:
                    messages.append(msg_data)
            except (ValueError, LookupError):
                logger.warning("Could not parse IMAP message %s", msg_id, exc_info=True)

        logger.info("Fetched %d new messages", len(messages))
        return messages

    async def fetch_message(self, message_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single message by ID and parse it."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")

        # PEEK reads the message without setting the mailbox's \Seen flag.
        response = await self._while_connected(self.client.fetch(message_id, "(BODY.PEEK[])"))
        if response.result != "OK" or len(response.lines) < 2:
            logger.warning("IMAP message %s was not returned", message_id)
            return None

        return await run_mail_work(self._decode_message, response.lines[1])

    @staticmethod
    def _decode_message(raw_email: bytes) -> Dict[str, Any]:
        reader_headers = parse_reader_headers(raw_email)
        message = email.message_from_bytes(raw_email)

        data = IMAPClient._parse_message(message)
        data["original_sha256"] = sha256(raw_email).hexdigest()
        data["reader_headers"] = reader_headers
        return data

    @staticmethod
    def _parse_message(message: Message) -> Dict[str, Any]:
        """Parse email.Message into a structured dict."""
        
        def decode_str(value: str) -> str:
            """Decode email header string."""
            if not value:
                return ""
            decoded_parts = decode_header(value)
            result = []
            for content, charset in decoded_parts:
                if isinstance(content, bytes):
                    result.append(content.decode(charset or "utf-8", errors="replace"))
                else:
                    result.append(content)
            return " ".join(result)

        subject = decode_str(message.get("Subject", ""))
        sender = decode_str(message.get("From", ""))
        to = decode_str(message.get("To", ""))
        cc = decode_str(message.get("Cc", ""))
        date = message.get("Date", "")
        message_id = message.get("Message-ID", "")

        # Extract body
        body_text = ""
        body_html = ""
        attachments = []

        if message.is_multipart():
            for part in message.walk():
                content_type = part.get_content_type()
                content_disposition = str(part.get("Content-Disposition", ""))

                if "attachment" in content_disposition:
                    filename = part.get_filename()
                    if filename:
                        attachments.append({
                            "filename": decode_str(filename),
                            "content_type": content_type,
                            "size": len(part.get_payload(decode=True) or b""),
                        })
                elif content_type == "text/plain" and not body_text:
                    body_text = part.get_payload(decode=True).decode(errors="replace")
                elif content_type == "text/html" and not body_html:
                    body_html = part.get_payload(decode=True).decode(errors="replace")
        else:
            # Single part message
            content_type = message.get_content_type()
            payload = message.get_payload(decode=True)
            if payload:
                if content_type == "text/plain":
                    body_text = payload.decode(errors="replace")
                elif content_type == "text/html":
                    body_html = payload.decode(errors="replace")

        return {
            "message_id": message_id,
            "parents": re.findall(r"<[^<>\s]+>", " ".join(
                str(message.get(name, "")) for name in ("References", "In-Reply-To")
            )),
            "subject": subject,
            "sender": sender,
            "recipients": [to, cc] if cc else [to],
            "date": date,
            "body_text": body_text,
            "body_html": body_html,
            "attachments": attachments,
        }

    async def idle(self, callback, timeout: int = 1740, *, on_change=None) -> None:
        """
        Enter IDLE mode and call callback when new messages arrive.
        
        Args:
            callback: Async function to call when new messages are detected
            timeout: IDLE timeout in seconds (default 29 minutes, RFC recommends < 30min)
        """
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")

        idle = await self._while_connected(
            asyncio.wait_for(self.client.idle_start(timeout=timeout), timeout=self.client.timeout)
        )
        try:
            while True:
                lines = await self._while_connected(self.client.wait_server_push(timeout=timeout))
                if lines == aioimaplib.STOP_WAIT_SERVER_PUSH:
                    break
                if any(re.fullmatch(rb"(?:\* )?\d+ (?:EXISTS|EXPUNGE)", line, re.I) for line in lines):
                    if on_change:
                        on_change()
                    break
        except asyncio.TimeoutError:
            pass
        finally:
            if self._connection_lost.is_set():
                idle.cancel()
                await asyncio.gather(idle, return_exceptions=True)
            elif self.client.has_pending_idle():
                self.client.idle_done()

        response = await self._while_connected(asyncio.wait_for(idle, timeout=self.client.timeout))
        if response.result != "OK":
            raise ConnectionError("IMAP IDLE failed")
        await callback()

    async def mark_as_read(self, message_id: str) -> None:
        """Mark a message as read."""
        if not self.client:
            raise ConnectionError("Not connected to IMAP server")

        await self.client.store(message_id, "+FLAGS", r"(\Seen)")
        logger.debug("Marked message %s as read", message_id)
