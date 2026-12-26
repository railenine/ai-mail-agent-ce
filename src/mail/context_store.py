"""Mailbox-local visit stamps and explicitly confirmed terms. No bodies or quotes."""
import hashlib
import os
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.config import settings
from src.mail.message_marks import batches, owner_key


def _check(path, expected):
    info = path.lstat()
    if not expected(info.st_mode) or (os.name == "posix" and
            (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077)):
        raise PermissionError("Unexpected context store permissions")


@contextmanager
def _store(owner, write=False):
    path = Path(settings.mail_storage_path) / ".hermes-context" / (owner + ".sqlite3")
    if write:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        _check(path.parent, stat.S_ISDIR)
        _check(path, stat.S_ISREG)
    except FileNotFoundError:
        if not write:
            yield None
            return
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            pass  # Another request created the file first.
        _check(path, stat.S_ISREG)
    con = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
    try:
        with con:
            if write:
                con.execute("BEGIN IMMEDIATE")
                con.execute("CREATE TABLE IF NOT EXISTS visits (group_key TEXT, email_id INTEGER, visited TEXT NOT NULL,"
                            " PRIMARY KEY(group_key, email_id)) WITHOUT ROWID")
                con.execute("CREATE TABLE IF NOT EXISTS glossary (id INTEGER PRIMARY KEY, version INTEGER, data TEXT)")
            yield con
    finally:
        con.close()


def _has_table(con, table):
    return con is not None and con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()


def _visits(con, group_key, ids):
    known = {}
    if _has_table(con, "visits"):
        for batch in batches(ids):
            marks = ",".join("?" * len(batch))
            known.update(con.execute(
                f"SELECT email_id, visited FROM visits WHERE group_key=? AND email_id IN ({marks})",
                [group_key, *batch],
            ))
    return known


def unseen_ids(group_key, ids):
    with _store(owner_key()) as con:
        known = _visits(con, group_key, ids)
    return [mid for mid in ids if mid not in known]


def record_visit(group_key, ids):
    # Recheck under the write lock. Two open tabs cannot both claim a first
    # visit. Never discard ids omitted from a partial response. Anchor changes
    # and late arrivals with a date before the previous visit are harmless.
    with _store(owner_key(), write=True) as con:
        known = _visits(con, group_key, ids)
        previous = max(known.values(), default=None)
        visited = datetime.now(timezone.utc).isoformat()
        con.executemany("INSERT OR REPLACE INTO visits VALUES (?,?,?)",
                        ((group_key, mid, visited) for mid in ids))
    return previous, visited, [mid for mid in ids if mid not in known]


class ChangedGlossary(Exception):
    pass


def glossary(revision=None, data=None):
    owner = owner_key()

    def tag(version):
        return hashlib.sha256(f"{owner}:glossary:{version}".encode()).hexdigest()

    with _store(owner, write=data is not None) as con:
        row = (_has_table(con, "glossary") and
               con.execute("SELECT version,data FROM glossary WHERE id=1").fetchone())
        version, current = row or (0, '{"items":[]}')
        if data is not None:
            if tag(version) != revision:
                raise ChangedGlossary
            version += 1
            con.execute("INSERT OR REPLACE INTO glossary VALUES (1,?,?)", (version, data))
            current = data
    return tag(version), current
