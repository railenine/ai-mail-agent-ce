"""Portable Community backups. Only the trusted host ever sees the recovery key.

A manifest authenticates the complete file set and its metadata. It does not
encrypt mail. Keep the destination private and the key on a different medium.
"""
from contextlib import contextmanager, nullcontext, suppress
from functools import wraps
import hashlib
import heapq
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tarfile
import time

import community_updater as updater


class BackupError(updater.Stop):
    """Fixed messages safe to display in the local manager."""


INVALID = "Не удалось подтвердить целостность копии. Проверьте ключ и все файлы."
UNSAFE = "Проверьте доступ к локальной папке. Ссылки и общие каталоги не поддерживаются."
BAD_KEY = "Ключ восстановления недоступен или повреждён. Выберите сохранённый ключ."
EXPORT_ERROR = "Ключ не записан. Выберите новое имя файла в отдельной личной папке."
WRITE_ERROR = "Не удалось сохранить копию. Проверьте доступ к папке и свободное место."
BLOCK = 1024 * 1024
PAYLOAD = (".env", "database.dump", "archive.tar")
FILES = (*PAYLOAD, "checksums.json")
CONTENTS = (*FILES, "manifest.json")
DOMAIN = b"community-backup-v1\0"
_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, tarfile.TarError)


def _guard(message):
    def decorate(fn):
        @wraps(fn)
        def run(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except _ERRORS:
                raise BackupError(message) from None
        return run
    return decorate


def _check(test, message=INVALID):
    if not test:
        raise BackupError(message)


def _directory(folder, *, private=False):
    _check(folder.is_absolute() and ".." not in folder.parts and not folder.drive.startswith("\\\\"), UNSAFE)
    for part in (*reversed(folder.parents), folder):
        info = part.lstat()
        _check(stat.S_ISDIR(info.st_mode) and not getattr(info, "st_reparse_tag", 0), UNSAFE)
    if private and os.name != "nt":
        _check(info.st_uid == os.getuid() and not info.st_mode & 0o077, UNSAFE)
    return info


def _regular(path):
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not getattr(info, "st_reparse_tag", 0))
    return info


@contextmanager
def _read(path):
    before = _regular(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        _check(os.path.samestat(before, os.fstat(stream.fileno())))
        yield stream
        after = _regular(path)
        _check(os.path.samestat(before, after) and before.st_size == after.st_size
               and before.st_mtime_ns == after.st_mtime_ns)


def _small(path, maximum):
    with _read(path) as stream:
        data = stream.read(maximum + 1)
    _check(0 < len(data) <= maximum)
    return data


def _sync(folder):
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def _create(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def _secret(secret):
    _check(isinstance(secret, bytes) and len(secret) == 32, BAD_KEY)
    return secret


@_guard(BAD_KEY)
def read_key(path: Path):
    _directory(path.parent)
    return _secret(_small(path, 32))


@_guard(EXPORT_ERROR)
def export_key(secret: bytes, path: Path):
    _secret(secret)
    _directory(path.parent)
    _check(path.suffix.lower() == ".key" and ":" not in path.name, EXPORT_ERROR)
    with _create(path) as stream:
        stream.write(secret)
    _sync(path.parent)


@_guard(BAD_KEY)
def key(folder: Path, *, create=False):
    _directory(folder, private=True)
    path = folder / "backup.key"
    if create and not os.path.lexists(path):
        export_key(secrets.token_bytes(32), path)
    if os.name != "nt":
        info = _regular(path)
        _check(info.st_uid == os.getuid() and not info.st_mode & 0o077, BAD_KEY)
    return read_key(path)


@contextmanager
def _temporary(parent, name):
    """Remove only known files in our own still-identical temporary directory."""
    try:
        _directory(parent, private=True)
        path = parent / name
        path.mkdir(mode=0o700)
        original = _directory(path, private=True)
    except _ERRORS:
        raise BackupError(WRITE_ERROR) from None
    try:
        yield path
    finally:
        with suppress(OSError, BackupError):
            if os.path.samestat(original, _directory(path, private=True)):
                for item in CONTENTS:
                    (path / item).unlink(missing_ok=True)
                path.rmdir()


def stage(storage: Path):
    return _temporary(storage, ".partial-" + secrets.token_hex(16))


def _canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _signed(fields, secret):
    tag = hmac.digest(_secret(secret), DOMAIN + _canonical(fields), "sha256").hex()
    return _canonical(dict(fields, hmac=tag))


def _meta(fields):
    _check(type(fields["format"]) is int and fields["format"] == 1)
    _check(re.fullmatch(r"[a-f0-9]{32}", fields["id"]))
    _check(type(fields["created"]) is int and 0 < fields["created"] < 2**40)
    _check(re.fullmatch(updater.trusted.VERSION, fields["version"], re.ASCII))
    _check(fields["reason"] in ("manual", "scheduled"))
    files = fields["files"]
    _check(set(files) == set(FILES))
    for item in files.values():
        _check(set(item) == {"bytes", "sha256"} and re.fullmatch(r"[a-f0-9]{64}", item["sha256"]))
        _check(type(item["bytes"]) is int and 0 < item["bytes"] < 2**63)
    return dict(id=fields["id"], created=fields["created"], version=fields["version"],
                reason=fields["reason"], bytes=sum(f["bytes"] for f in files.values()), valid=True)


def _listing(path, expected):
    _directory(path)
    remaining = set(expected)
    with os.scandir(path) as entries:
        for item in entries:
            _check(item.name in remaining)
            remaining.remove(item.name)
            _regular(path / item.name)
    _check(not remaining)


def _manifest(path, secret):
    _listing(path, CONTENTS)
    raw = _small(path / "manifest.json", 4096)
    fields = json.loads(raw)
    _check(isinstance(fields, dict) and set(fields) == {"id", "created", "version", "reason",
                                                         "format", "files", "hmac"})
    del fields["hmac"]
    _check(hmac.compare_digest(raw, _signed(fields, secret)))
    _check(fields["id"] == path.name)
    info = _meta(fields)
    for name in FILES:
        _check(_regular(path / name).st_size == fields["files"][name]["bytes"])
    return info, fields["files"], raw


class _TarReader:
    """Bound tarfile's variable-length GNU/PAX metadata before allocation."""

    def __init__(self, stream):
        self.stream = stream
        self.seek = stream.seek
        self.tell = stream.tell

    def read(self, size):
        _check(0 <= size <= BLOCK)
        return self.stream.read(size)


def _archive(stream):
    # Parse plain tar only. Never unpack mail or create host paths.
    names = set()
    required_dirs = set()
    budget = 256 * BLOCK
    with tarfile.open(fileobj=_TarReader(stream), mode="r:") as archive:
        for member in archive:
            _check(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                   and member.sparse is None and not member.linkname and member.size >= 0)
            _check(not member.isdir() or member.size == 0)
            _check(set(member.pax_headers) <= {"path", "size", "mtime", "atime", "ctime"})
            name = member.name.removeprefix("./")
            budget -= len(name)
            _check(len(names) < 2_000_000 and budget >= 0 and 1 <= len(name) <= 4096)
            _check(name not in names and (name not in required_dirs or member.isdir()))
            _check(not re.search(r"[\x00-\x1f\\:\x7f]", name))
            if name == ".":
                _check(member.isdir())
            else:
                parts = name.split("/")
                _check(len(parts) <= 64 and all(p not in ("", ".", "..") for p in parts))
                for i in range(1, len(parts)):
                    parent = "/".join(parts[:i])
                    _check(parent not in names or parent in required_dirs)
                    if parent not in required_dirs:
                        budget -= len(parent) + 128
                        _check(budget >= 0)
                    required_dirs.add(parent)
            if member.isdir():
                required_dirs.add(name)
            names.add(name)
            archive.members.clear()
        # tarfile may accept a truncated stream or a second archive after EOF.
        stream.seek(archive.offset)
        _check(stream.read(1024) == bytes(1024))
        while chunk := stream.read(BLOCK):
            _check(chunk.count(0) == len(chunk))
        _check(stream.tell() % 512 == 0)


def _scan(path, expected=None, copy=None):
    raw = _small(path / "checksums.json", 4096)
    sums = json.loads(raw)
    _check(isinstance(sums, dict) and set(sums) == set(PAYLOAD))
    files = {"checksums.json": dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())}
    if copy:
        with _create(copy / "checksums.json") as out:
            out.write(raw)
    for name in PAYLOAD:
        with _read(path / name) as stream:
            size = os.fstat(stream.fileno()).st_size
            _check(size > 0 and (expected is None or expected[name]["bytes"] == size))
            if name == ".env":
                _check(size <= 65536)
            if name == "database.dump":
                _check(stream.read(5) == b"PGDMP")
                stream.seek(0)
            digest = hashlib.sha256()
            with (_create(copy / name) if copy else nullcontext()) as out:
                remaining = size
                while remaining:
                    chunk = stream.read(min(BLOCK, remaining))
                    _check(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if out:
                        out.write(chunk)
            _check(not stream.read(1) and digest.hexdigest() == sums[name])
            files[name] = dict(bytes=size, sha256=sums[name])
    _check(expected is None or expected == files)
    with _read((copy or path) / "archive.tar") as stream:
        _archive(stream)
    return files


@_guard(WRITE_ERROR)
def checksums(path: Path):
    """Run the full first pass only after the original server is healthy."""
    _directory(path, private=True)
    _listing(path, PAYLOAD)
    sums = {}
    for name in PAYLOAD:
        with _read(path / name) as stream:
            sums[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    with _create(path / "checksums.json") as out:
        out.write(_canonical(sums))


@_guard(WRITE_ERROR)
def publish(path: Path, secret: bytes, version: str, reason="manual"):
    """Seal a completed Docker backup and publish by one same-device rename."""
    _check(re.fullmatch(r"\.partial-[a-f0-9]{32}", path.name), UNSAFE)
    _directory(path.parent, private=True)
    _directory(path, private=True)
    _listing(path, FILES)
    fields = dict(format=1, id=path.name[-32:], created=int(time.time()), version=version,
                  reason=reason, files=_scan(path))
    info = _meta(fields)
    target = path.with_name(info["id"])
    _check(not os.path.lexists(target), WRITE_ERROR)
    with _create(path / "manifest.json") as out:
        out.write(_signed(fields, secret))
    _sync(path)
    path.rename(target)
    _sync(target.parent)
    return info


@_guard(INVALID)
def verify(path: Path, secret: bytes):
    info, files, _ = _manifest(path, secret)
    _scan(path, files)
    return info


@contextmanager
def verified_copy(path: Path, secret: bytes, parent: Path):
    """Only hand a fully checked private copy to Docker, never the source."""
    _check(re.fullmatch(r"[a-f0-9]{32}", path.name))
    with stage(parent) as tmp, _temporary(tmp, path.name) as copy:
        try:
            info, files, raw = _manifest(path, secret)
            _check(shutil.disk_usage(tmp).free > info["bytes"] + len(raw),
                   "Недостаточно места для проверки копии перед восстановлением.")
            _scan(path, files, copy)
            with _create(copy / "manifest.json") as out:
                out.write(raw)
        except _ERRORS:
            raise BackupError(INVALID) from None
        yield copy


def _rows(storage, secret, entries):
    for item in entries:
        if not re.fullmatch(r"[a-f0-9]{32}", item.name):
            continue
        try:
            row, _, _ = _manifest(storage / item.name, secret)
        except (*_ERRORS, BackupError):
            row = dict(id=item.name, created=0, version="", reason="", bytes=0, valid=False)
        yield row


@_guard(UNSAFE)
def catalog(storage: Path, secret: bytes, limit=100):
    """Authenticate headers and lengths only. An explicit Verify checks all bytes."""
    _directory(storage, private=True)
    _secret(secret)
    with os.scandir(storage) as entries:
        return heapq.nlargest(limit, _rows(storage, secret, entries), key=lambda x: (x["created"], x["id"]))
