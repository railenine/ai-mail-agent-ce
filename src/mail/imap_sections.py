"""Bounded, single-UID IMAP BODYSTRUCTURE and section FETCH replies."""

import re
from dataclasses import dataclass
from hashlib import sha256

MAX_MESSAGE_SIZE = (1 << 32) - 1  # IMAP RFC822.SIZE is a 32-bit unsigned number.
STRUCTURE_LIMIT = 64 * 1024
SECTION_HEADER_LIMIT = 16 * 1024
SECTION_CHUNK_BYTES = 1024 * 1024
MAX_SECTION_DEPTH = 16
MAX_SECTION_PARTS = 256
SECTION = re.compile(r"[1-9][0-9]{0,2}(?:\.[1-9][0-9]{0,2}){0,15}", re.ASCII)
_FETCH_START = re.compile(rb"[1-9][0-9]{0,9} FETCH \(", re.I)
_LITERAL_END = re.compile(rb"\{([0-9]{1,10})\}$")
_ATTR = re.compile(rb" *(UID|RFC822\.SIZE|BODY\[[0-9.A-Z]*\]<[0-9]{1,10}>) ([0-9]{1,10}|\{[0-9]{1,10}\})(?= |$)", re.I)
_WORD = re.compile(rb"[A-Z0-9!#$%&'*+\-.^_`|~]{1,100}", re.I)


class InvalidSection(ValueError):
    """The response did not prove the requested message or section."""


@dataclass(frozen=True)
class Section:
    number: str
    octets: int
    media_type: str
    encoding: str
    top_level: bool


@dataclass(frozen=True)
class BodyStructure:
    digest: str
    attachments: tuple[Section, ...]


def section_literal(lines, uid: int, size: int, section: str, offset: int, expected: int | None, limit: int):
    """Accept exactly one response with the requested partial origin, size and UID."""
    if len(lines) != 3 or len(lines[0]) + len(lines[2]) > 2048 or not 0 < len(lines[1]) <= limit:
        return None
    start, raw, end = map(bytes, lines)
    fetch = _FETCH_START.match(start)
    if not fetch or not end.endswith(b")"):
        return None
    before, after = start[fetch.end():], end[:-1]
    marker = _LITERAL_END.search(before)
    if not marker or int(marker[1]) != len(raw) or (expected is not None and len(raw) != expected):
        return None
    actual = {}
    for part in (before, after):
        while part:
            match = _ATTR.match(part)
            if match is None or match[1].upper() in actual:
                return None
            actual[match[1].upper()] = match[2]
            part = part[match.end():]
    requested = f"BODY[{section.upper()}]<{offset}>".encode("ascii")
    if set(actual) == {b"UID", b"RFC822.SIZE", requested} and (
        actual[requested] == marker[0] and actual[b"UID"].isdigit() and int(actual[b"UID"]) == uid
        and actual[b"RFC822.SIZE"].isdigit() and int(actual[b"RFC822.SIZE"]) == size
    ):
        return raw
    return None


def _structure_wire(lines) -> bytes:
    if not lines or len(lines) > 193 or sum(map(len, lines)) > STRUCTURE_LIMIT:
        raise InvalidSection
    pieces = []
    index = 0
    while index < len(lines):
        line = bytes(lines[index])
        pieces.append(line)
        index += 1
        marker = _LITERAL_END.search(line)
        if not marker:
            if index != len(lines):
                raise InvalidSection
            break
        size = int(marker[1])
        if index == len(lines) or size != len(lines[index]) or size > 8192:
            raise InvalidSection
        pieces.extend((b"\r\n", bytes(lines[index])))
        index += 1
    return b"".join(pieces)


class _Reader:
    def __init__(self, wire: bytes, pos: int):
        self.wire = wire
        self.pos = pos
        self.tokens = 0

    def spaces(self):
        while self.wire[self.pos:self.pos + 1] == b" ":
            self.pos += 1

    def atom(self):
        start = self.pos
        while self.pos < len(self.wire) and self.wire[self.pos] not in b" ()\r\n":
            self.pos += 1
            if self.pos - start > 100:
                raise InvalidSection
        if start == self.pos:
            raise InvalidSection
        return self.wire[start:self.pos]

    def value(self, depth=0):
        self.spaces()
        self.tokens += 1
        if depth > MAX_SECTION_DEPTH + 12 or self.tokens > 8192:
            raise InvalidSection
        initial = self.wire[self.pos:self.pos + 1]
        if initial == b"(":
            self.pos += 1
            result = []
            self.spaces()
            while self.wire[self.pos:self.pos + 1] != b")":
                result.append(self.value(depth + 1))
                self.spaces()
            self.pos += 1
            if not result:
                raise InvalidSection
            return tuple(result)
        if initial == b'"':
            self.pos += 1
            result = bytearray()
            while self.pos < len(self.wire) and len(result) <= 8192:
                char = self.wire[self.pos:self.pos + 1]
                self.pos += 1
                if char == b'"':
                    return bytes(result)
                if char == b"\\":
                    char = self.wire[self.pos:self.pos + 1]
                    self.pos += 1
                    if char not in (b'"', b"\\"):
                        raise InvalidSection
                if char in (b"\r", b"\n", b"\0"):
                    raise InvalidSection
                result.extend(char)
            raise InvalidSection
        if initial == b"{":
            marker = re.match(rb"\{([0-9]{1,5})\}\r\n", self.wire[self.pos:self.pos + 12])
            if not marker:
                raise InvalidSection
            size = int(marker[1])
            self.pos += marker.end()
            end = self.pos + size
            if size > 8192 or end > len(self.wire):
                raise InvalidSection
            result = self.wire[self.pos:end]
            self.pos = end
            return result
        token = self.atom()
        if token.upper() == b"NIL":
            return None
        if token.isdigit() and len(token) <= 10 and int(token) <= MAX_MESSAGE_SIZE:
            return int(token)
        raise InvalidSection


def _word(value):
    if not isinstance(value, bytes) or not _WORD.fullmatch(value):
        raise InvalidSection
    return value.decode("ascii").lower()


def _params(value):
    if value is None:
        return set()
    if not isinstance(value, tuple) or len(value) % 2:
        raise InvalidSection
    keys = set()
    for key, val in zip(value[::2], value[1::2]):
        normalized = _word(key)
        if normalized in keys or not isinstance(val, bytes):
            raise InvalidSection
        keys.add(normalized)
    return keys


def _attachment_sections(root, size: int, *, for_indicator=False):
    stack = [(root, ())]
    sections = []
    walked = 0
    while stack:
        node, path = stack.pop()
        walked += 1
        if not isinstance(node, tuple) or not node or len(path) > MAX_SECTION_DEPTH or walked > MAX_SECTION_PARTS:
            raise InvalidSection
        if isinstance(node[0], tuple):
            child_count = next((i for i, item in enumerate(node) if not isinstance(item, tuple)), None)
            if child_count is None or child_count >= MAX_SECTION_PARTS:
                raise InvalidSection
            _word(node[child_count])  # multipart subtype
            stack.extend((node[i], path + (i + 1,)) for i in range(child_count - 1, -1, -1))
            continue
        if len(node) < 7:
            raise InvalidSection
        main, subtype = _word(node[0]), _word(node[1])
        params = _params(node[2])
        encoding, octets = _word(node[5]), node[6]
        if main == "multipart" or type(octets) is not int or not 0 <= octets <= size:
            raise InvalidSection
        if main == "message":  # No forwarding/encapsulated sections.
            continue
        fields = 8 if main == "text" else 7
        if len(node) < fields or (main == "text" and type(node[7]) is not int):
            raise InvalidSection
        disposition = node[fields + 1] if len(node) > fields + 1 else None
        disp = None
        disp_params = set()
        if disposition is not None:
            if not isinstance(disposition, tuple) or len(disposition) != 2:
                raise InvalidSection
            disp, disp_params = _word(disposition[0]), _params(disposition[1])
        named = any(key == "name" or key.startswith("name*") for key in params) or any(
            key == "filename" or key.startswith("filename*") for key in disp_params
        )
        if for_indicator and main == "image" and disp == "inline":
            continue
        if disp == "attachment" or (named and node[3] is None):
            number = ".".join(map(str, path or (1,)))
            sections.append(Section(number, octets, f"{main}/{subtype}", encoding, not path))
    return tuple(sections)


def _structure_fields(lines):
    wire = _structure_wire(lines)
    start = _FETCH_START.match(wire)
    if not start:
        raise InvalidSection
    reader = _Reader(wire, start.end())
    observed = {}
    while wire[reader.pos:reader.pos + 1] != b")":
        key = reader.atom().upper()
        if key in observed or key not in {b"UID", b"RFC822.SIZE", b"BODYSTRUCTURE"}:
            raise InvalidSection
        if wire[reader.pos:reader.pos + 1] != b" ":
            raise InvalidSection
        observed[key] = reader.value()
        reader.spaces()
    if reader.pos + 1 != len(wire):
        raise InvalidSection
    return observed


def attachment_structure_uids(lines, requested):
    """Split FETCH replies on record boundaries, respecting literal filenames."""
    found = set()
    start = 0
    while start < len(lines):
        end = start + 1
        while end < len(lines) and _LITERAL_END.search(lines[end - 1]):
            end += 2
        try:
            observed = _structure_fields(lines[start:end])
            uid = observed.get(b"UID")
            size = observed.get(b"RFC822.SIZE")
            if type(uid) is int and uid in requested and type(size) is int:
                if _attachment_sections(observed.get(b"BODYSTRUCTURE"), size, for_indicator=True):
                    found.add(uid)
        except InvalidSection:
            pass
        start = end
    return found


def parse_body_structure(lines, uid: int, size: int) -> BodyStructure | None:
    """Parse FETCH metadata independently of field order and IMAP string quoting."""
    try:
        observed = _structure_fields(lines)
        if observed.get(b"UID") != uid or observed.get(b"RFC822.SIZE") != size:
            return None
        root = observed.get(b"BODYSTRUCTURE")
        sections = _attachment_sections(root, size)
        return BodyStructure(sha256(repr(root).encode("ascii")).hexdigest(), sections)
    except InvalidSection:
        return None
