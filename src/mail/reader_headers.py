"""Per-message addressing for the reader, independent of grouping and filters."""

import hashlib
import os
import re
import stat
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email import policy
from email.errors import MessageError, MissingHeaderBodySeparatorDefect, NonASCIILocalPartDefect
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock

Recipients = tuple[tuple[str, ...] | None, tuple[str, ...] | None]
UNKNOWN: Recipients = (None, None)


@dataclass(frozen=True, slots=True)
class ReaderHeaders:
    subject: str | None = None
    to_addresses: tuple[str, ...] | None = None
    cc_addresses: tuple[str, ...] | None = None
    sent_at: datetime | None = None
    own_id: str | None = field(default=None, compare=False)


UNKNOWN_HEADERS = ReaderHeaders()
HEADER_LIMIT = 64 * 1024
VERIFY_LIMIT = 32 * 1024 * 1024  # Total cold verification bytes per detail request.
FILE_LIMIT = 256  # Bound opens even when a local thread is very large.
_CACHE_LIMIT = 128
_LINE_END = rb"(?:\r\n|(?<!\r)\n)"
_HEADER_END = re.compile(rb"(?:\A|" + _LINE_END + rb")" + _LINE_END)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_HEADER_ERRORS = (AttributeError, IndexError, LookupError, MessageError, RecursionError, TypeError, ValueError)
_cache: OrderedDict[tuple, ReaderHeaders] = OrderedDict()
_cache_lock = Lock()


def header_end(raw: bytes) -> int | None:
    boundary = _HEADER_END.search(raw)
    return boundary.end() if boundary else None


def display_text(value: str) -> str:
    # Avoid control line breaks and lone RFC 6532 decoding surrogates in JSON.
    return value.replace("\x00", "").replace("\r", " ").replace("\n", " ").encode(
        "utf-8", "replace",
    ).decode("utf-8")


def mail_date(raw) -> datetime | None:
    try:
        date = parsedate_to_datetime(str(raw))
        return date if date.tzinfo else date.replace(tzinfo=UTC)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _addresses(headers) -> tuple[str, ...] | None:
    addresses = []
    for header in headers:
        if any(not isinstance(defect, NonASCIILocalPartDefect) for defect in header.defects):
            return None
        addresses.extend(display_text(str(address)) for address in header.addresses)
    return tuple(addresses)


def message_recipients(message) -> Recipients:
    if any(isinstance(defect, MissingHeaderBodySeparatorDefect) for defect in message.defects):
        return UNKNOWN

    def read(name):
        try:
            return _addresses(message.get_all(name, ()))
        except _HEADER_ERRORS:
            return None

    return read("To"), read("Cc")


def _bounded_header_end(prefix: bytes, *, complete: bool) -> int | None:
    end = header_end(prefix)
    if end is not None:
        return end
    # A complete original may contain only headers.
    if complete and prefix.endswith(b"\n"):
        return len(prefix)
    return None


def _parse_header_block(raw: bytes) -> ReaderHeaders:
    try:
        message = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    except _HEADER_ERRORS:
        return UNKNOWN_HEADERS
    if any(isinstance(defect, MissingHeaderBodySeparatorDefect) for defect in message.defects):
        return UNKNOWN_HEADERS
    try:
        subject = message.get("Subject")
        text = display_text(str(subject)) if subject is not None else None
    except _HEADER_ERRORS:
        text = None
    to, cc = message_recipients(message)
    own_id = re.search(r"<[^<>\s]+>", str(message.get("Message-ID", "")))
    return ReaderHeaders(text, to, cc, mail_date(message.get("Date")), own_id[0] if own_id else None)


def parse_reader_headers(raw: bytes) -> ReaderHeaders:
    """Parse reader headers from a complete original MIME byte string, not decoded fields."""
    prefix = raw[:HEADER_LIMIT]
    end = _bounded_header_end(prefix, complete=len(prefix) == len(raw))
    return _parse_header_block(prefix[:end]) if end is not None else UNKNOWN_HEADERS


def _revision(status: os.stat_result) -> tuple[int, ...]:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def _open_original(path: Path):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow and os.open in os.supports_dir_fd:
        directory = os.open(path.parent, flags | os.O_DIRECTORY | nofollow)
        try:
            fd = os.open(path.name, flags | nofollow, dir_fd=directory)
        finally:
            os.close(directory)
    else:
        fd = os.open(path, flags)
    return os.fdopen(fd, "rb")


def read_archived_headers(root: str, stored_paths: list[str | None]) -> list[ReaderHeaders]:
    """Read headers from verified canonical originals in a worker."""
    remaining = VERIFY_LIMIT
    checks = FILE_LIMIT
    results = []
    try:
        archive = Path(root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        archive = None

    for stored_path in stored_paths:
        result = UNKNOWN_HEADERS
        try:
            if stored_path and checks and archive is not None:
                checks -= 1
                path = Path(stored_path)
                digest = path.stem
                if path.suffix == ".eml" and _DIGEST.fullmatch(digest):
                    expected = archive / digest[:2] / f"{digest}.eml"
                    if path == expected and expected.resolve(strict=True) == expected:
                        with _open_original(expected) as source:
                            status = os.fstat(source.fileno())
                            if stat.S_ISREG(status.st_mode):
                                result, spent = _read_original_headers(source, expected, status, remaining)
                                remaining -= spent
        except (OSError, RuntimeError, *_HEADER_ERRORS):
            pass
        results.append(result)
    return results


def _read_original_headers(source, path: Path, status: os.stat_result, budget: int) -> tuple[ReaderHeaders, int]:
    revision = _revision(status)
    key = path, revision
    # Windows st_ctime is creation time, not a reliable change marker.
    if os.name != "nt":
        with _cache_lock:
            if key in _cache:
                _cache.move_to_end(key)
                return _cache[key], 0
    size = status.st_size
    if not 0 < size <= budget:
        return UNKNOWN_HEADERS, 0
    try:
        prefix = source.read(min(size, HEADER_LIMIT))
        end = _bounded_header_end(prefix, complete=len(prefix) == size)
        if end is None:
            return UNKNOWN_HEADERS, len(prefix)
        # Retain only the header prefix. Verification streams the body in bounded
        # chunks and never constructs a MIME tree or loads an entire original.
        digest = hashlib.sha256(prefix)
        unread = size - len(prefix)
        while unread > 0:
            chunk = source.read(min(unread, HEADER_LIMIT))
            if not chunk:
                break
            digest.update(chunk)
            unread -= len(chunk)
        if unread or _revision(os.fstat(source.fileno())) != revision or digest.hexdigest() != path.stem:
            return UNKNOWN_HEADERS, size
        result = _parse_header_block(prefix[:end])
        if os.name != "nt":
            with _cache_lock:
                _cache[key] = result
                _cache.move_to_end(key)
                if len(_cache) > _CACHE_LIMIT:
                    _cache.popitem(last=False)
        return result, size
    except (OSError, *_HEADER_ERRORS):
        return UNKNOWN_HEADERS, size
