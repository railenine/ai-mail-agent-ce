from datetime import datetime
from hashlib import sha256
import json
import os

import pytest

from src.mail import archive_checkpoints as store
from src.mail.archive_headers import MAX_LOCATIONS, ArchiveHeaders, _Known


INBOX = "INBOX", b"INBOX", 55
EMPTY = "Пустая", b"", 3


@pytest.fixture
def saved(tmp_path):
    identity = object(), "imap.example.test", 993, "owner@example.test", True, tmp_path
    cache = ArchiveHeaders(identity)
    cache.folders = {
        INBOX: {8: _Known("<archive@example.test>", datetime.fromisoformat("2026-03-02T09:00:00+03:00"), False, 4),
                9: _Known(None, None, True, 6)},
        EMPTY: {},
        ("Partial", None, 6): {7: _Known(None, None, False, 2)},
    }
    cache.checkpoints = {INBOX: (11, 2**63 + 1), EMPTY: (1, 21), ("Missing", b"Missing", 44): (7, 5)}
    store.save_checkpoints(cache)
    return cache, next(tmp_path.iterdir())


def test_verified_only_restart_and_owner_isolation(saved):
    cache, path = saved
    # Fresh DB engine after restart, same mailbox. No unverified rows or login.
    identity = (object(), *cache.identity[1:])
    restored = store.load_checkpoints(identity)
    assert restored.identity == identity
    assert restored.remaining == MAX_LOCATIONS - 2
    for attr in ("folders", "checkpoints"):
        assert getattr(restored, attr) == {k: getattr(cache, attr)[k] for k in (INBOX, EMPTY)}
    assert b"owner@example.test" not in path.read_bytes()
    if os.name == "posix":
        assert not path.stat().st_mode & 0o077
    for index, value in [(1, "other.test"), (2, 143), (3, "second@example.test"), (4, False)]:
        other = list(identity)
        other[index] = value
        assert store.load_checkpoints(tuple(other)) is None
        # A file copied into another mailbox's path is still rejected.
        other_path = store._scope(other)[1]
        store.write_private(other_path, path.read_bytes())
        assert store.load_checkpoints(tuple(other)) is None


def test_bad_cache_or_torn_write_falls_back(saved, monkeypatch, caplog):
    cache, path = saved
    original = path.read_bytes()
    path.write_bytes(original[:-4])
    assert store.load_checkpoints(cache.identity) is None
    path.write_bytes(original)
    monkeypatch.setattr(store, "_MAX_BYTES", len(original) - 1)
    assert store.load_checkpoints(cache.identity) is None
    store.save_checkpoints(cache)
    assert path.read_bytes() == original
    assert "example.test" not in caplog.text


@pytest.mark.parametrize("offset", [-120, 86402])
def test_expiry_and_clock_rollback(saved, monkeypatch, offset):
    cache, _ = saved
    now = store.time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + offset)
    assert store.load_checkpoints(cache.identity) is None


@pytest.mark.parametrize("record,field,value", [
    (0, 0, "unknown"), (1, 2, 0), (1, 3, 9), (1, 4, 2**64), (1, 5, MAX_LOCATIONS + 1),
    (2, 1, "x" * 513), (2, 2, "2026-01-02"), (2, 3, 1), (2, 4, False), (3, 0, 8),
])
def test_reject_invalid_records_even_with_valid_checksum(saved, record, field, value):
    cache, path = saved
    rows = [json.loads(row) for row in path.read_bytes()[32:].splitlines()]
    rows[record][field] = value
    body = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    path.write_bytes(sha256(body).digest() + body)
    assert store.load_checkpoints(cache.identity) is None


def test_failed_atomic_replace_keeps_previous_generation(saved, monkeypatch):
    cache, path = saved
    original = path.read_bytes()

    def fail(*args):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        cache.checkpoints.pop(INBOX)
        store.save_checkpoints(cache)
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]
    assert INBOX in store.load_checkpoints(cache.identity).folders


@pytest.mark.skipif(os.name != "posix", reason="Unix permissions")
def test_public_or_symlinked_file_is_not_trusted(saved):
    cache, path = saved
    path.chmod(0o644)
    assert store.load_checkpoints(cache.identity) is None
    path.chmod(0o600)
    destination = path.rename(path.with_suffix(".linked"))
    path.symlink_to(destination)
    assert store.load_checkpoints(cache.identity) is None
    store.save_checkpoints(cache)
    assert path.is_symlink()
