"""Restart hints for verified IMAP folders. Never authoritative over IMAP or archive links."""
from __future__ import annotations

from hashlib import sha256
import io
import json
import logging
import os
import stat
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.mail.owner_work_profile import write_private

if TYPE_CHECKING:
    from src.mail.archive_headers import ArchiveHeaders

logger = logging.getLogger(__name__)
_MAX_BYTES = 16 * 1024**2
_MAX_AGE = 86400
_MAX_FOLDERS = 4096
_VERSION = "imap-checkpoints-v1"


def _scope(identity):
    # The DB engine is process-local. Checkpoint ownership is the IMAP account
    # and mode on this private archive volume, not the current connection.
    owner = sha256(json.dumps(identity[1:-1], separators=(",", ":")).encode()).hexdigest()
    return owner, Path(identity[-1]) / f".archive-checkpoints-{owner}"


def _positive(value, bits=32):
    return type(value) is int and 0 < value < (1 << bits)


def _folder(path, wire, epoch, next_uid, modseq):
    if (not isinstance(path, str) or not 1 <= len(path) <= 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or (wire is not None and (not isinstance(wire, bytes) or len(wire) > 4096))
            or not _positive(epoch) or not _positive(next_uid) or not _positive(modseq, 64)):
        raise ValueError


def _header(uid, mid, sent, unread, email_id, next_uid):
    if (not _positive(uid) or uid >= next_uid or type(unread) is not bool
            or not _positive(email_id, 63)
            or (mid is not None and (not isinstance(mid, str) or len(mid) > 512 or "\0" in mid))
            or (sent is not None and (not isinstance(sent, datetime) or sent.tzinfo is None))):
        raise ValueError


def _encode(cache, owner):
    from src.mail.archive_headers import MAX_LOCATIONS

    content = io.BytesIO()

    def append(*row):
        content.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        if content.tell() + 32 > _MAX_BYTES:
            raise ValueError

    append(_VERSION, owner, int(time.time()))
    remaining = MAX_LOCATIONS
    paths = set()
    for key, (next_uid, modseq) in cache.checkpoints.items():
        if key not in cache.folders:
            continue
        path, wire, epoch = key
        _folder(path, wire, epoch, next_uid, modseq)
        rows = cache.folders[key]
        remaining -= len(rows)
        if path in paths or len(paths) >= _MAX_FOLDERS or remaining < 0:
            raise ValueError
        paths.add(path)
        append(path, wire.hex() if wire is not None else None, epoch, next_uid, modseq, len(rows))
        for uid, (mid, sent, unread, email_id) in rows.items():
            _header(uid, mid, sent, unread, email_id, next_uid)
            append(uid, mid, sent.isoformat() if sent else None, unread, email_id)
    body = content.getvalue()
    return sha256(body).digest() + body


def _decode(raw, identity, owner):
    from src.mail.archive_headers import ArchiveHeaders, _Known

    if len(raw) > _MAX_BYTES or sha256(raw[32:]).digest() != raw[:32]:
        raise ValueError
    stream = io.BytesIO(raw)
    stream.seek(32)

    def read(size):
        # Each line contains a single short record. Never expand an entire
        # untrusted JSON document into a second, unbounded object graph.
        line = stream.readline(16384)
        if not line.endswith(b"\n"):
            raise ValueError
        row = json.loads(line.decode())
        if not isinstance(row, list) or len(row) != size:
            raise ValueError
        return row

    version, saved_owner, timestamp = read(3)
    if (version != _VERSION or owner != saved_owner or type(timestamp) is not int
            or not 0 <= time.time() - timestamp <= _MAX_AGE):
        raise ValueError
    cache = ArchiveHeaders(identity)
    cache.checkpoints = {}
    paths = set()
    while stream.tell() < len(raw):
        path, name, epoch, next_uid, modseq, count = read(6)
        wire = bytes.fromhex(name) if name is not None else None
        _folder(path, wire, epoch, next_uid, modseq)
        if wire is not None and name != wire.hex():
            raise ValueError
        if (path in paths or len(paths) >= _MAX_FOLDERS or type(count) is not int
                or not 0 <= count <= cache.remaining):
            raise ValueError
        paths.add(path)
        rows = {}
        for _ in range(count):
            uid, mid, date, unread, email_id = read(5)
            sent = datetime.fromisoformat(date) if date is not None else None
            _header(uid, mid, sent, unread, email_id, next_uid)
            if uid in rows or (sent is not None and date != sent.isoformat()):
                raise ValueError
            rows[uid] = _Known(mid, sent, unread, email_id)
        key = path, wire, epoch
        cache.folders[key] = rows
        cache.checkpoints[key] = next_uid, modseq
        cache.remaining -= count
    return cache


def load_checkpoints(identity) -> ArchiveHeaders | None:
    try:
        owner, path = _scope(identity)
        if path.is_symlink():
            raise ValueError
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES
                    or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
                raise ValueError
            raw = stream.read(_MAX_BYTES + 1)
        return _decode(raw, identity, owner)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        logger.warning("IMAP checkpoints unavailable, invalid or expired; using a full scan")
        return None


def save_checkpoints(cache: ArchiveHeaders) -> None:
    try:
        owner, path = _scope(cache.identity)
        if path.is_symlink():
            raise ValueError
        write_private(path, _encode(cache, owner))
    except (OSError, TypeError, ValueError, OverflowError):
        logger.warning("Could not save IMAP checkpoints")
