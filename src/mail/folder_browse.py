"""Bounded IMAP previews and grouping by standard message headers."""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser

from src.mail.archive_attachments import MAX_MIME_LINES, _line_breaks, _parse_original, attachment_parts
from src.mail.html_preview import ImageBudget, format_mail_html, inline_images
from src.mail.live_attachments import LIVE_BODY_PREFIX_BYTES, live_attachment_candidates, manifest_prefix
from src.mail.live_pdf import _MIME_ERRORS, live_pdf_candidates
from src.mail.reader_headers import UNKNOWN, display_text, header_end, mail_date, message_recipients

FOLDER_WINDOW = 50
BODY_LIMIT = LIVE_BODY_PREFIX_BYTES
_UID = re.compile(rb"\bUID ([0-9]{1,10})\b", re.I)
_LITERAL_START = re.compile(rb"^\d+ FETCH .*\{([0-9]{1,10})\}$", re.I)
_FETCH_ROW = re.compile(rb"^\d+ FETCH\b", re.I)
_INTERNAL_DATE = re.compile(rb'\bINTERNALDATE "([^"]+)"', re.I)
_FLAGS = re.compile(rb"\bFLAGS \(([^)]*)\)", re.I)
_SIZE = re.compile(rb"\bRFC822\.SIZE ([0-9]{1,10})\b", re.I)
_BODY_FETCH = re.compile(rb"[1-9][0-9]* FETCH \((.*)\)", re.I)
_BODY_FETCH_ATTRIBUTE = re.compile(
    rb' *(?:(UID) ([0-9]{1,10})|(RFC822\.SIZE) ([0-9]{1,10})|'
    rb'(BODY\[\]<0>) \{([0-9]{1,10})\}|(FLAGS) \([^)\r\n]*\)|(INTERNALDATE) "[^"\r\n]+")(?= |$)',
    re.I,
)
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


class ReaderBodyUnavailable(RuntimeError):
    """The exact original was located, but its MIME preview cannot be presented."""


@dataclass(frozen=True)
class FolderHeader:
    uid: int
    subject: str
    sender: str
    received_at: datetime | None
    unread: bool
    message_id: str | None
    identifiers: tuple[str, ...]
    sent_at: datetime | None = field(default=None, compare=False)


def _fetch_literals(lines):
    index = 0
    while index + 1 < len(lines):
        start = bytes(lines[index])
        index += 1
        marker = _LITERAL_START.fullmatch(start)
        if not marker:
            continue
        data = bytes(lines[index])
        index += 1
        metadata = [start]
        while index < len(lines) and not _FETCH_ROW.match(lines[index]):
            metadata.append(bytes(lines[index]))
            index += 1
        attrs = b" ".join(metadata)
        uid = _UID.search(attrs)
        if uid and len(data) == int(marker[1]):
            yield int(uid[1]), attrs, data


def _body_literal_size(uid: int, attrs: bytes, raw: bytes, limit: int) -> int | None:
    """Require an exact UID, size and initial bounded BODY[] literal."""
    row = _BODY_FETCH.fullmatch(attrs)
    if not row or not 0 < len(raw) <= limit:
        return None
    remaining = row[1]
    values = {}
    while remaining.strip(b" "):
        match = _BODY_FETCH_ATTRIBUTE.match(remaining)
        if not match:
            return None
        key = (match[1] or match[3] or match[5] or match[7] or match[8]).upper()
        if key in values:
            return None
        value = match[2] or match[4] or match[6]
        values[key] = int(value) if value is not None else None
        remaining = remaining[match.end():]
    size = values.get(b"RFC822.SIZE")
    if (
        values.get(b"UID") == uid
        and size is not None and len(raw) == min(size, limit)
        and values.get(b"BODY[]<0>") == len(raw)
    ):
        return size
    return None


def bounded_folder_literal(lines, uid: int, limit: int, *, expected_size: int | None = None) -> bytes | None:
    """Extract exactly one validated partial or full single-UID PEEK literal."""
    literals = iter(_fetch_literals(lines))
    row = next(literals, None)
    if row is None or next(literals, None) is not None:
        return None
    observed_uid, attrs, raw = row
    size = _body_literal_size(uid, attrs, raw, limit)
    return raw if observed_uid == uid and size == (len(raw) if expected_size is None else expected_size) else None


def complete_folder_message(lines, uid: int) -> bytes | None:
    return bounded_folder_literal(lines, uid, BODY_LIMIT)


def _received_at(attrs, message) -> datetime | None:
    internal_date = _INTERNAL_DATE.search(attrs)
    if internal_date:
        parsed = mail_date(internal_date[1].decode("ascii", "replace").replace("-", " ", 2))
        if parsed:
            return parsed
    return mail_date(message.get("Date"))


class _PlainHTML(HTMLParser):
    """Text-only fallback; does not interpret links, images or styles."""

    hidden_tags = {"script", "style", "head", "template"}
    breaks = {"address", "blockquote", "br", "div", "h1", "h2", "h3", "li", "p", "tr"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = []
        self.quote_depth = 0

    def add(self, value):
        self.parts.append((self.quote_depth, value))

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden_tags:
            self.hidden.append(tag)
        elif not self.hidden and tag == "blockquote":
            self.add("\n")
            self.quote_depth += 1
        elif not self.hidden and tag in self.breaks:
            self.add("\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag == "blockquote":
            self.add("\n")
            self.quote_depth = max(0, self.quote_depth - 1)
        elif tag in self.breaks - {"br"}:
            self.add("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.add(data)

    def text(self):
        lines, current, depth = [], "", 0
        for quoted, value in self.parts:
            for index, segment in enumerate(value.split("\n")):
                if index:
                    if current.strip():
                        lines.append((">" * depth + " " if depth else "") + current.strip())
                    current, depth = "", 0
                current += segment
                if segment.strip():
                    depth = max(depth, quoted)
        if current.strip():
            lines.append((">" * depth + " " if depth else "") + current.strip())
        return "\n".join(lines)


def _message_ids(message) -> tuple[str | None, tuple[str, ...]]:
    # EmailPolicy parses structured headers on every get(), even on the
    # same message. Reuse the parsed IDs without changing reference order.
    own = _MESSAGE_ID.findall(str(message.get("Message-ID", "")))
    refs = _MESSAGE_ID.findall(str(message.get("References", "")))
    replies = _MESSAGE_ID.findall(str(message.get("In-Reply-To", "")))
    return own[0] if own else None, tuple(dict.fromkeys((*refs, *replies, *own)))


def _is_unread(attrs):
    flags = _FLAGS.search(attrs)
    return not flags or rb"\seen" not in flags[1].lower().split()


def parse_folder_headers(lines) -> list[FolderHeader]:
    return parse_header_literals(_fetch_literals(lines))


def parse_header_literals(literals) -> list[FolderHeader]:
    headers = {}
    parser = BytesParser(policy=policy.default)
    for uid, attrs, raw in literals:
        message = parser.parsebytes(raw, headersonly=True)
        own_id, identifiers = _message_ids(message)
        headers[uid] = FolderHeader(
            uid=uid, subject=str(message.get("Subject", "")).strip() or "(Без темы)",
            sender=str(message.get("From", "")).strip() or "(Неизвестный отправитель)",
            received_at=_received_at(attrs, message),
            unread=_is_unread(attrs),
            message_id=own_id,
            identifiers=identifiers,
            sent_at=mail_date(message.get("Date")),
        )
    return sorted(headers.values(), key=lambda header: header.uid)


def _reader_metadata(message, uid: int, attrs: bytes, complete_headers: bool) -> dict:
    """Share the reader and grouping fields between MIME previews and header-only reads."""
    subject = str(message.get("Subject", ""))
    to, cc = message_recipients(message) if complete_headers else UNKNOWN
    own_id, identifiers = _message_ids(message)
    return {
        "uid": uid,
        "subject": subject,
        "reader_subject": display_text(subject) if complete_headers and subject else None,
        "sender": str(message.get("From", "")).strip() or "(Неизвестный отправитель)",
        "to": list(to) if to is not None else None,
        "cc": list(cc) if cc is not None else None,
        "received_at": _received_at(attrs, message),
        "sent_at": mail_date(message.get("Date")),
        "unread": _is_unread(attrs),
        "message_id": own_id,
        "identifiers": identifiers,
    }


def parse_reader_header_row(uid: int, attrs: bytes, raw: bytes) -> dict:
    if header_end(raw) != len(raw):
        raise ValueError("Incomplete reader header block")
    message = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    if message.defects:
        raise ValueError("Invalid reader header block")
    return _reader_metadata(message, uid, attrs, True)


def cargo_scope(subject: str) -> tuple[str, ...]:
    """Exact cargo set, not order numbers elsewhere in a logistics subject."""
    matches = re.findall(r"\bгруз(?:ы)?\s*№?\s*(\d+(?:\s*\+\s*\d+)*)(?![\w+])", subject, re.I)
    return tuple(sorted({number for match in matches for number in re.findall(r"\d+", match)}))


def nov_scope(subject: str) -> str:
    # Keep the entire date/number: NOV 6, NOV 69 and NOV 6.9 are distinct.
    values = set(re.findall(r"\bNOV[\s№#:\-]*([0-9]+(?:[./-][0-9]+)*)(?!\w|[./-]\d)", subject, re.I))
    return values.pop() if len(values) == 1 else ""


def movement_keys(subjects):
    """Resolve NOV-only subjects using explicit NOV/cargo pairs, never transitively."""
    pairs = [(cargo_scope(subject), nov_scope(subject)) for subject in subjects]
    aliases = {}
    for cargo, nov in pairs:
        if cargo and nov:
            aliases.setdefault(nov, set()).add(cargo)
    keys = []
    for cargo, nov in pairs:
        if not cargo and len(aliases.get(nov, ())) == 1:
            cargo = next(iter(aliases[nov]))
        keys.append(("cargo", *cargo) if cargo else ("nov", nov) if nov else ())
    return keys


def normalize_subject(subject):
    subject = re.sub(r"^(?:\s*(?:re|fw|fwd|aw|ответ|пересл)\s*:\s*)+", "", subject, flags=re.I)
    subject = " ".join(subject.casefold().split())
    return re.sub(r"(?<=\() +| +(?=\))", "", subject)


def topic_key(subject, sender, own_id, identifiers):
    """Fallback for independent messages only; explicit replies keep their ancestry."""
    if any(ref != own_id for ref in identifiers):
        return None
    subject = normalize_subject(subject)
    address = parseaddr(sender)[1].casefold()
    if subject and subject != "(без темы)" and re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", address):
        return subject, address


def group_headers(headers: list[FolderHeader], *, by_cargo=False, no_topic_match=(), sent_links=()) -> list[list[FolderHeader]]:
    # A shared ancestor can connect replies even when the parent is outside this window.
    parents = {header.uid: header.uid for header in headers}
    seen = {}

    def root(uid):
        while parents[uid] != uid:
            uid = parents[uid]
        return uid

    scopes = movement_keys(h.subject for h in headers) if by_cargo else [()] * len(headers)
    for header, scope in zip(headers, scopes):
        if not by_cargo and header.uid not in no_topic_match:
            # The subject/sender key is also a recovery path for malformed or
            # incomplete References headers. Explicit reply links below still
            # preserve ancestry and may connect messages with different senders.
            topic = topic_key(header.subject, header.sender, header.message_id, (header.message_id,))
            if topic:
                parents[root(header.uid)] = root(seen.setdefault(("topic", topic), header.uid))
        for identifier in (("",) if scope else header.identifiers):
            key = (scope, identifier)
            parents[root(header.uid)] = root(seen.setdefault(key, header.uid))

    for source, sent in sent_links:
        if source in parents and sent in parents:
            parents[root(sent)] = root(source)

    groups = {}
    for header in sorted(headers, key=lambda item: item.uid):
        groups.setdefault(root(header.uid), []).append(header)
    return sorted(groups.values(), key=lambda group: group[-1].uid, reverse=True)


def parse_folder_messages(lines, requested_uids: set[int], *, budget=None) -> list[dict]:
    budget = budget or ImageBudget()
    messages = {}
    literals = [(uid, attrs, raw) for uid, attrs, raw in _fetch_literals(lines) if uid in requested_uids]
    occurrences = Counter(uid for uid, _, _ in literals)
    for uid, attrs, raw in literals:
        if len(raw) > BODY_LIMIT or _line_breaks(raw) > MAX_MIME_LINES:
            continue
        try:
            message = _parse_original(raw)
        except _MIME_ERRORS:
            continue
        part = message.get_body(preferencelist=("plain", "html"))
        try:
            full_text = part.get_content() if part else ""
            if part and part.get_content_type() == "text/html":
                parser = _PlainHTML()
                parser.feed(full_text)
                parser.close()
                full_text = parser.text()
        except (LookupError, ValueError):
            full_text = ""
        size = _SIZE.search(attrs)
        truncated = int(size[1]) > len(raw) if size else len(raw) >= BODY_LIMIT
        html_part = message.get_body(preferencelist=("html",))
        html = None
        images = None
        before = budget.remaining
        try:
            html = html_part.get_content() if html_part else None
            images = inline_images(message, truncated=truncated) if html else None
            formatted = format_mail_html(html, images, budget=budget)
        except _MIME_ERRORS:
            formatted = None
        complete_headers = header_end(raw) is not None or (not truncated and raw.endswith(b"\n"))
        displayed = []
        for attachment in message.iter_attachments():
            filename = attachment.get_filename()
            if filename:
                displayed.append((attachment, str(filename)))
                if len(displayed) == 20:
                    break
        observed_size = _body_literal_size(uid, attrs, raw, BODY_LIMIT) if occurrences[uid] == 1 else None
        try:
            has_files = any(item.is_attachment for item in attachment_parts(message))
        except _MIME_ERRORS:
            has_files = False
        messages[uid] = {
            **_reader_metadata(message, uid, attrs, complete_headers),
            "body_text": full_text,
            "formatted": formatted,
            "attachments": [name for _, name in displayed],
            "has_attachments": has_files,
            "truncated": truncated,
        }
        if observed_size == len(raw):
            if displayed and (pdf := live_pdf_candidates(message, raw, displayed)) is not None:
                messages[uid]["_live_pdf_candidates"] = pdf
            if (candidates := live_attachment_candidates(message, raw, displayed)) is not None:
                messages[uid]["_live_attachment_candidates"] = candidates
        elif observed_size is not None and (prefix := manifest_prefix(raw, observed_size)) is not None:
            messages[uid]["_live_attachment_prefix"] = prefix
            if html and images and images.missing:
                messages[uid]["_live_cid_html"] = (html, before - budget.remaining)
    return [messages[uid] for uid in sorted(messages)]


def parse_exact_reader_message(lines, uid: int) -> dict | None:
    """Require one matching, size-checked response before presenting an exact card."""
    literals = list(_fetch_literals(lines))
    if len(literals) != 1:
        return None
    observed_uid, attrs, raw = literals[0]
    if observed_uid != uid or _body_literal_size(uid, attrs, raw, BODY_LIMIT) is None:
        return None
    try:
        message = next(iter(parse_folder_messages(lines, {uid})), None)
    except _MIME_ERRORS as exc:
        raise ReaderBodyUnavailable("Verified message MIME is not presentable") from exc
    if message is None:
        raise ReaderBodyUnavailable("Verified message MIME is not presentable")
    flags = _FLAGS.search(attrs)
    if flags and rb"\deleted" in flags[1].lower().split():
        # A stale search hit can still be fetchable until EXPUNGE.
        message["_deleted"] = True
    return message
