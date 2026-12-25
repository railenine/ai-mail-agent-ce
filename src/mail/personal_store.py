"""Private, per-owner annotations, deliberately outside the mail and AI indexes."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import stat
import time
from uuid import uuid4

from src.config import settings
from src.mail.message_marks import owner_key


class Conflict(Exception):
    """Revision, original message or title assignment changed."""


def _path():
    return Path(settings.mail_storage_path) / ".personal" / (owner_key() + ".sqlite3")


def _private(path, *, directory=False):
    mode = path.lstat()
    valid = stat.S_ISDIR(mode.st_mode) if directory else stat.S_ISREG(mode.st_mode) and mode.st_nlink == 1
    if not valid or (os.name == "posix" and (mode.st_uid != os.geteuid() or mode.st_mode & 0o077)):
        raise PermissionError("Unsafe personal store")


@contextmanager
def _transaction():
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(path.parent, directory=True)
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    except FileExistsError:
        pass
    _private(path)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA secure_delete = ON")
        # Serialize the revision check and title collision check across processes.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS entries (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, text TEXT NOT NULL,
            pinned INTEGER NOT NULL, version INTEGER NOT NULL, created INTEGER NOT NULL,
            updated INTEGER NOT NULL, edit_id TEXT, edit_version INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS anchors (
            entry TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            email_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, position INTEGER NOT NULL,
            PRIMARY KEY(entry,email_id))""")
        db.execute("CREATE INDEX IF NOT EXISTS by_original ON anchors(email_id,fingerprint)")
        yield db


def _entries(db, key):
    where = "" if key is None else " WHERE id=?"
    params = () if key is None else (key,)
    rows = {r["id"]: dict(r, pinned=bool(r["pinned"]), anchors={})
            for r in db.execute("SELECT * FROM entries" + where + " ORDER BY pinned DESC, updated DESC, id", params)}
    where = "" if key is None else " WHERE entry=?"
    for entry, email_id, fingerprint in db.execute(
        "SELECT entry,email_id,fingerprint FROM anchors" + where + " ORDER BY position", params
    ):
        rows[entry]["anchors"][email_id] = fingerprint
    return list(rows.values())


def read(key=None):
    if not _path().exists():
        return []
    with _transaction() as db:
        return _entries(db, key)


def save(change, anchors):
    key = change.id or uuid4().hex
    stamp = time.time_ns() // 1_000_000
    with _transaction() as db:
        if change.id:
            updated = db.execute("""UPDATE entries SET text=?, pinned=?, updated=?, edit_id=?, edit_version=?,
                                  version=version+1 WHERE id=? AND version=? AND kind=? AND scope=?""",
                                 (change.text, change.pinned, stamp, change.edit_id, change.edit_version,
                                  key, change.version, change.kind, change.scope))
            if updated.rowcount != 1:
                raise Conflict
            db.execute("DELETE FROM anchors WHERE entry=?", (key,))
        else:
            db.execute("INSERT INTO entries VALUES (?,?,?,?,?,1,?,?,?,?)",
                       (key, change.kind, change.scope, change.text, change.pinned, stamp, stamp,
                        change.edit_id, change.edit_version))
        db.executemany("INSERT INTO anchors VALUES(?,?,?,?)",
                       ((key, uid, digest, index) for index, (uid, digest) in enumerate(anchors.items())))
        if change.kind == "title" and db.execute("""
            SELECT 1 FROM anchors a JOIN anchors b USING(email_id, fingerprint)
            JOIN entries e ON e.id=b.entry WHERE a.entry=? AND b.entry<>? AND e.kind='title' LIMIT 1
        """, (key, key)).fetchone():
            raise Conflict
        return _entries(db, key)[0]


def delete(key, version):
    with _transaction() as db:
        if db.execute("DELETE FROM entries WHERE id=? AND version=?", (key, version)).rowcount != 1:
            raise Conflict
