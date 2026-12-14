"""Metadata proof and bounded transfer decoding for large live MIME files."""

import asyncio
import base64
import binascii
import re
from dataclasses import dataclass
from email import policy
from email.errors import MessageError
from email.parser import BytesHeaderParser
from hashlib import sha256

from anyio import CancelScope, to_thread

from src.mail.imap_sections import SECTION_HEADER_LIMIT, Section

MAX_SECTION_FILE_BYTES = 128 * 1024 * 1024
MAX_SECTION_WIRE_BYTES = 180 * 1024 * 1024
MAX_DISCOVERY_ATTACHMENTS = 64
MAX_FILENAME_BYTES = 512
ENCODINGS = {"base64", "quoted-printable", "7bit", "8bit", "binary"}
_IDENTITY = {"7bit", "8bit", "binary"}
_INVALID_FILENAME = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_INVALID_QP = re.compile(rb"[^\x09\x20-\x7e]|=(?![0-9A-Fa-f]{2}|$)|[ \t]$")


@dataclass(frozen=True)
class SectionAttachment:
    section: Section
    filename: str
    part_id: int
    version: str

    def unavailable_reason(self) -> str | None:
        if self.section.encoding not in ENCODINGS:
            return "unsupported-encoding"
        if not self.section.octets:
            return "empty"
        if self.section.octets > (
            MAX_SECTION_FILE_BYTES if self.section.encoding in _IDENTITY else MAX_SECTION_WIRE_BYTES
        ):
            return "too-large"
        return None


def section_attachment(raw: bytes, structure_digest: str, section: Section, part_id: int) -> SectionAttachment | None:
    if not 0 < len(raw) < SECTION_HEADER_LIMIT or not (raw == b"\r\n" or raw.endswith(b"\r\n\r\n")):
        return None
    if raw.find(b"\r\n\r\n") not in (-1, len(raw) - 4):
        return None
    try:
        msg = BytesHeaderParser(policy=policy.default).parsebytes(raw)
        relevant = [msg.get_all(name, []) for name in (
            "Content-Type", "Content-Transfer-Encoding", "Content-Disposition", "Content-ID",
        )]
        if msg.defects or any(len(headers) > 1 or any(header.defects for header in headers) for headers in relevant):
            return None
        disposition = msg.get_content_disposition()
        filename = msg.get_filename()
        encoding = str(msg.get("Content-Transfer-Encoding", "7bit")).strip().lower()
        if (
            msg.get_content_type() != section.media_type or encoding != section.encoding
            or not (disposition == "attachment" or (filename and not relevant[3]))
        ):
            return None
        filename = str(filename or "Вложение").replace("\x00", "")
        if _INVALID_FILENAME.search(filename) or not 0 < len(filename.encode("utf-8")) <= MAX_FILENAME_BYTES:
            return None
    except (AttributeError, LookupError, MessageError, RecursionError, ValueError):
        return None
    # Scope the proof to the exact header and BODYSTRUCTURE. The token separately
    # binds the selected numeric section and ordinal to immutable IMAP identity.
    version = sha256(
        f"section-v1:{structure_digest}:{section.number}:{part_id}:".encode("ascii") + raw,
    ).hexdigest()
    return SectionAttachment(section, filename, part_id, version)


async def spool_io(function, *args):
    """Wait for each bounded I/O operation before its caller can close the spool."""
    task = asyncio.create_task(to_thread.run_sync(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            # An ASGI task can be cancelled while a disk operation is already
            # running in a worker. The owner must not close that file yet.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
        if not task.cancelled():
            task.exception()
        raise


class InvalidAttachment(ValueError):
    pass


class SectionDecoder:
    """Incremental, strict MIME transfer decoder with a decoded-bytes ceiling."""

    def __init__(self, encoding: str, output):
        if encoding not in ENCODINGS:
            raise InvalidAttachment
        self.encoding = encoding
        self.output = output
        self.carry = b""
        self.written = 0
        self.soft_line = False

    def _write(self, data):
        if self.written + len(data) > MAX_SECTION_FILE_BYTES:
            raise InvalidAttachment
        if self.output.write(data) != len(data):
            raise OSError("Incomplete attachment spool write")
        self.written += len(data)

    def feed(self, chunk: bytes):
        if self.encoding in _IDENTITY:
            if self.encoding == "7bit" and not chunk.isascii():
                raise InvalidAttachment
            self._write(chunk)
            return
        if self.encoding == "quoted-printable":
            data = self.carry + chunk
            boundary = data.rfind(b"\r\n") + 2
            if boundary > 1:
                lines, self.carry = data[:boundary], data[boundary:]
                if any(len(line) > 76 or _INVALID_QP.search(line) for line in lines[:-2].split(b"\r\n")):
                    raise InvalidAttachment
                self.soft_line = lines.endswith(b"=\r\n")
                self._write(binascii.a2b_qp(lines))
            else:
                self.carry = data
            if len(self.carry) > 77:  # may include the CR of the next CRLF
                raise InvalidAttachment
            return
        data = self.carry + chunk.translate(None, b" \t\r\n")
        if len(data) <= 4:
            self.carry = data
            return
        # Keep the last quartet until EOF to check its complete padding.
        boundary = ((len(data) - 1) // 4) * 4
        ready, self.carry = data[:boundary], data[boundary:]
        if b"=" in ready:
            raise InvalidAttachment
        try:
            self._write(base64.b64decode(ready, validate=True))
        except binascii.Error as exc:
            raise InvalidAttachment from exc

    def finish(self) -> int:
        if self.encoding == "base64":
            try:
                tail = base64.b64decode(self.carry, validate=True)
            except binascii.Error as exc:
                raise InvalidAttachment from exc
            if len(self.carry) != 4 or base64.b64encode(tail) != self.carry:
                raise InvalidAttachment
            self._write(tail)
        elif self.encoding == "quoted-printable":
            if (
                len(self.carry) > 76 or self.carry.endswith(b"=") or _INVALID_QP.search(self.carry)
                or (not self.carry and self.soft_line)
            ):
                raise InvalidAttachment
            self._write(binascii.a2b_qp(self.carry))
        if not self.written:
            raise InvalidAttachment
        self.output.seek(0)
        return self.written
