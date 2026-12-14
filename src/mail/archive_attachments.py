"""Read an individual MIME attachment from the content-addressed archive."""

import hashlib
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from email import policy
from email.errors import (
    InvalidBase64CharactersDefect,
    InvalidBase64LengthDefect,
    InvalidBase64PaddingDefect,
    MessageError,
)
from email.message import EmailMessage
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

MAX_ORIGINAL_BYTES = 32 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024
MAX_MIME_PARTS = 1024
MAX_MIME_DEPTH = 30
MAX_MIME_LINES = 512 * 1024
MAX_PREVIEW_BYTES = 64 * 1024 * 1024
MAX_PREVIEW_LINES = 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASE64_DEFECTS = (InvalidBase64CharactersDefect, InvalidBase64LengthDefect, InvalidBase64PaddingDefect)


class ArchiveUnavailable(Exception):
    """The original or MIME part could not be verified."""


class ArchiveLimitExceeded(Exception):
    """The original exceeds the individual download resource limits."""


@dataclass(frozen=True)
class AttachmentPart:
    walk_index: int
    part_id: int
    part: EmailMessage
    filename: str
    downloadable: bool

    @property
    def is_attachment(self) -> bool:
        # Distinguish files from named signature images, even without a CID.
        return self.downloadable and not (
            self.part.get_content_maintype() == "image" and self.part.get_content_disposition() == "inline"
        )


@dataclass(frozen=True)
class VerifiedOriginal:
    message: EmailMessage
    sha256: str
    within_download_limits: bool


def is_original_sha256(value: str) -> bool:
    return _DIGEST.fullmatch(value) is not None


def _parts(message: EmailMessage, *, bounded: bool):
    stack = [(message, 0, False)]
    index = 0
    while stack:
        part, depth, nested_mail = stack.pop()
        if bounded and (index >= MAX_MIME_PARTS or depth > MAX_MIME_DEPTH):
            raise ArchiveLimitExceeded
        yield index, part, nested_mail
        if part.is_multipart():
            nested_mail = nested_mail or part.get_content_maintype() == "message"
            stack.extend((child, depth + 1, nested_mail) for child in reversed(part.get_payload()))
        index += 1


def attachment_parts(message: EmailMessage, *, bounded: bool = True):
    """Assign the slots in the legacy attachments list, including unavailable slots."""
    part_id = 0
    for index, part, nested_mail in _parts(message, bounded=bounded):
        name = part.get_filename()
        disposition = part.get_content_disposition()
        if not name and disposition != "attachment":
            continue
        downloadable = (
            not nested_mail
            and not part.is_multipart()
            and part.get_content_maintype() not in {"multipart", "message"}
            and (disposition == "attachment" or "Content-ID" not in part)
        )
        yield AttachmentPart(index, part_id, part, str(name or "Вложение").replace("\x00", ""), downloadable)
        part_id += 1


def _line_breaks(raw: bytes) -> int:
    # The stdlib parser retains line objects; a small-byte message with millions
    # of short lines would otherwise punch through the intended memory budget.
    return raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n")


def download_ids(message: EmailMessage, raw: bytes) -> set[int]:
    """Cache eligible slots only for originals within the download limits."""
    if len(raw) > MAX_ORIGINAL_BYTES or _line_breaks(raw) > MAX_MIME_LINES:
        return set()
    try:
        return {item.part_id for item in attachment_parts(message) if item.downloadable}
    except ArchiveLimitExceeded:
        return set()


def stored_original(root: str, stored_path: str | None) -> Path | None:
    """Resolve a regular content-addressed original inside this archive."""
    if not stored_path:
        return None
    try:
        path = Path(stored_path)
        digest = path.stem
        if path.suffix != ".eml" or not is_original_sha256(digest):
            return None
        expected = Path(root).resolve(strict=True) / digest[:2] / path.name
        if path == expected and expected.resolve(strict=True) == expected and expected.is_file():
            return expected
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def read_verified_original(
    root: str, stored_path: str, *, preview: bool = False, original_sha256: str | None = None,
    observed_prefix: tuple[int, int, str] | None = None,
) -> VerifiedOriginal:
    """Read only the canonical regular file and verify exactly the bytes we parse."""
    byte_limit = max(MAX_ORIGINAL_BYTES, MAX_PREVIEW_BYTES) if preview else MAX_ORIGINAL_BYTES
    line_limit = max(MAX_MIME_LINES, MAX_PREVIEW_LINES) if preview else MAX_MIME_LINES
    try:
        expected = stored_original(root, stored_path)
        if expected is None:
            raise ArchiveUnavailable
        digest = expected.stem
        if original_sha256 is not None and original_sha256 != digest:
            raise ArchiveUnavailable

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if nofollow and os.open in os.supports_dir_fd:
            # Pin the shard directory; don't follow a replaced shard or final symlink.
            directory = os.open(expected.parent, flags | os.O_DIRECTORY | nofollow)
            try:
                fd = os.open(expected.name, flags | nofollow, dir_fd=directory)
            finally:
                os.close(directory)
        else:
            fd = os.open(expected, flags)
        with os.fdopen(fd, "rb") as source:
            status = os.fstat(source.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise ArchiveUnavailable
            if observed_prefix and status.st_size != observed_prefix[0]:
                raise ArchiveUnavailable
            if status.st_size > byte_limit:
                raise ArchiveLimitExceeded
            raw = source.read(byte_limit + 1)
        if len(raw) > byte_limit:
            raise ArchiveLimitExceeded
        lines = _line_breaks(raw)
        if lines > line_limit:
            raise ArchiveLimitExceeded
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ArchiveUnavailable
        if observed_prefix:
            size, prefix_length, prefix_sha256 = observed_prefix
            if not 0 < prefix_length < size == len(raw) or hashlib.sha256(raw[:prefix_length]).hexdigest() != prefix_sha256:
                raise ArchiveUnavailable
        return VerifiedOriginal(
            _parse_original(raw), digest, len(raw) <= MAX_ORIGINAL_BYTES and lines <= MAX_MIME_LINES,
        )
    except RecursionError as exc:
        raise ArchiveLimitExceeded from exc
    except (OSError, RuntimeError, ValueError, TypeError, MessageError, LookupError, AttributeError) as exc:
        raise ArchiveUnavailable from exc


def _parse_original(raw: bytes) -> EmailMessage:
    # Count as the parser builds the tree; check depth iteratively before any
    # downstream recursive walkers can use it.
    count = 0

    def make_part(*, policy):
        nonlocal count
        count += 1
        if count > MAX_MIME_PARTS:
            raise ArchiveLimitExceeded
        return EmailMessage(policy=policy)

    message = BytesParser(policy=policy.default.clone(message_factory=make_part)).parse(BytesIO(raw))
    for _ in _parts(message, bounded=True):
        pass
    return message


def payload_is_downloadable(part: EmailMessage, payload: bytes | None) -> bool:
    """Validate the decoded bytes; base64 defects are registered during decoding."""
    return (
        payload is not None
        and len(payload) <= MAX_ATTACHMENT_BYTES
        and not any(isinstance(defect, _BASE64_DEFECTS) for defect in part.defects)
    )


def available_attachment(item: AttachmentPart) -> bool:
    if not item.downloadable:
        return False
    try:
        return payload_is_downloadable(item.part, item.part.get_payload(decode=True))
    except (ValueError, TypeError, MessageError, LookupError, AttributeError, RecursionError):
        return False


def read_attachment(root: str, stored_path: str, part_id: int, original_sha256: str) -> tuple[str, bytes]:
    original = read_verified_original(root, stored_path, original_sha256=original_sha256)
    try:
        for item in attachment_parts(original.message):
            if item.part_id != part_id:
                continue
            if not item.downloadable:
                break
            payload = item.part.get_payload(decode=True)
            if payload is None or any(isinstance(defect, _BASE64_DEFECTS) for defect in item.part.defects):
                break
            if len(payload) > MAX_ATTACHMENT_BYTES:
                raise ArchiveLimitExceeded
            return item.filename, payload
    except RecursionError as exc:
        raise ArchiveLimitExceeded from exc
    except (ValueError, TypeError, MessageError, LookupError, AttributeError) as exc:
        raise ArchiveUnavailable from exc
    raise ArchiveUnavailable


def attachment_disposition(filename: str) -> str:
    # Strip both POSIX and Windows path segments and control/format characters.
    start = max(filename.rfind("/"), filename.rfind("\\")) + 1
    filename = "".join(
        "_" if char in '<>:"|?*' else char
        for char in filename[start:start + 150] if not unicodedata.category(char).startswith("C")
    ).strip(" .") or "attachment"
    if re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", filename.partition(".")[0]):
        filename = "_" + filename
    fallback = filename if filename.isascii() and "%" not in filename else "attachment"
    return f'''attachment; filename="{fallback}"; filename*=UTF-8''{quote(filename, safe="")}'''
