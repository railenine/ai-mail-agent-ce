"""Validate a complete RFC 7162 UID FETCH delta against the selected mailbox."""

import re
from typing import TYPE_CHECKING

from src.mail.imap_move import valid_uid

if TYPE_CHECKING:
    from src.mail.archive_headers import _Known

_MAX_MODSEQ = 2**63 - 1
_FETCH = re.compile(rb"([1-9][0-9]{0,9}) FETCH \(([^\r\n]+)\)", re.I)
_FIELD = re.compile(
    rb"(?:UID (?P<uid>[1-9][0-9]{0,9})|MODSEQ \((?P<mod>[1-9][0-9]{0,18})\)|"
    rb"FLAGS \((?P<flags>[^()\r\n]*)\))(?: (?=.)|$)", re.I,
)
_FLAG = re.compile(rb'\\?[^\x00-\x20\x7f-\xff(){%*"\\\]]+')
_EARLIER = re.compile(rb"VANISHED \(EARLIER\) ([0-9,:]+)", re.I)
_RANGE = re.compile(rb"([1-9][0-9]{0,9})(?::([1-9][0-9]{0,9}))?")
_ERROR = "Incomplete or inconsistent archive delta"


def parse_modseq_fetch(line):
    row = _FETCH.fullmatch(line)
    if not row:
        raise ConnectionError(_ERROR)
    fields = {}
    pos = 0
    while pos < len(row[2]):
        field = _FIELD.match(row[2], pos)
        if not field or field.lastgroup in fields:
            raise ConnectionError(_ERROR)
        fields[field.lastgroup] = field[field.lastgroup]
        pos = field.end()
    if len(fields) != 3:
        raise ConnectionError(_ERROR)
    flags = fields["flags"].lower().split(b" ") if fields["flags"] else []
    if not all(map(_FLAG.fullmatch, flags)) or len(set(flags)) != len(flags):
        raise ConnectionError(_ERROR)
    return int(row[1]), int(fields["uid"]), int(fields["mod"]), rb"\seen" not in flags


def _remove_earlier(flags, uid_set):
    # A server may also report historical gaps. If a UID wasn't in this
    # snapshot, request a census rather than guessing which copy disappeared.
    for item in uid_set.split(b","):
        match = _RANGE.fullmatch(item)
        if not match:
            raise ConnectionError(_ERROR)
        first, last = int(match[1]), int(match[2] or match[1])
        if last < first or last - first >= len(flags):
            raise ConnectionError(_ERROR)
        for uid in range(first, last + 1):
            if flags.pop(uid, None) is None:
                raise ConnectionError(_ERROR)


def apply_delta(known: dict[int, "_Known"], checkpoint: tuple[int, int], current: tuple[int, int],
                total: int, lines: list[bytes], *, qresync: bool) -> dict[int, bool]:
    """Return UID -> unread for this epoch, or require a full scan. Never edit the prior snapshot."""
    for point in (checkpoint, current):
        if (not isinstance(point, tuple) or len(point) != 2 or not valid_uid(point[0])
                or type(point[1]) is not int or not 1 <= point[1] <= _MAX_MODSEQ):
            raise ConnectionError(_ERROR)
    prior_next, prior_mod = checkpoint
    next_uid, high = current
    if (type(total) is not int or not 0 <= total < next_uid or next_uid < prior_next or high < prior_mod
            or (high == prior_mod and (lines or next_uid != prior_next))):
        raise ConnectionError(_ERROR)

    flags = {}
    for uid, header in known.items():
        if not valid_uid(uid) or uid >= prior_next or type(header.unread) is not bool:
            raise ConnectionError(_ERROR)
        flags[uid] = header.unread
    updates = {}
    removed = False
    highest_seen = prior_mod
    for line in lines:
        if not isinstance(line, bytes) or len(line) > 65536:
            raise ConnectionError(_ERROR)
        if vanished := _EARLIER.fullmatch(line):
            if not qresync or updates:
                raise ConnectionError(_ERROR)
            _remove_earlier(flags, vanished[1])
            removed = True
            continue
        seq, uid, mod, unread = parse_modseq_fetch(line)
        if (seq > total or uid >= next_uid or uid in updates or (uid < prior_next and uid not in flags)
                or not prior_mod < mod <= high):
            raise ConnectionError(_ERROR)
        highest_seen = max(highest_seen, mod)
        updates[uid] = seq
        flags[uid] = unread

    # An expunge can advance HIGHESTMODSEQ without a matching FETCH.
    # Otherwise, never advance past a change missing from the response.
    if len(flags) != total or (not removed and highest_seen != high):
        raise ConnectionError(_ERROR)
    if next_uid > prior_next and not any(uid >= prior_next for uid in updates):
        raise ConnectionError(_ERROR)
    if updates:
        for seq, uid in enumerate(sorted(flags), 1):
            if uid in updates and updates[uid] != seq:
                raise ConnectionError(_ERROR)
    return flags
