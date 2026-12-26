"""Owner-private project labels and verified archive references, never mail content."""
import json
from uuid import uuid4

from src.mail.context_store import _has_table, _store
from src.mail.message_marks import owner_key


class Conflict(Exception):
    """The project has changed since it was opened."""


def all_projects():
    with _store(owner_key()) as db:
        if not _has_table(db, "projects"):
            return []
        return [dict(id=key, name=name, version=version, count=count)
                for key, name, version, count in db.execute(
                    "SELECT id,name,version,entries FROM projects ORDER BY rowid DESC")]


def linked_projects():
    with _store(owner_key()) as db:
        if not _has_table(db, "projects"):
            return []
        rows = db.execute("SELECT id,name,links FROM projects WHERE entries>0 ORDER BY rowid DESC")
        return [dict(id=key, name=name, links=json.loads(links)) for key, name, links in rows]


def read(key):
    with _store(owner_key()) as db:
        if _has_table(db, "projects"):
            row = db.execute("SELECT name,version,links FROM projects WHERE id=?", (key,)).fetchone()
            if row:
                return dict(id=key, name=row[0], version=row[1], links=json.loads(row[2]))
    return None


def write(key, version, name, links):
    payload = json.dumps(links, ensure_ascii=False)
    with _store(owner_key(), write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
            entries INTEGER NOT NULL, links TEXT NOT NULL)""")
        if key is None:
            key, version = uuid4().hex, 1
            db.execute("INSERT INTO projects VALUES (?,?,?,?,?)", (key, name, version, len(links), payload))
        else:
            changed = db.execute("UPDATE projects SET name=?,version=version+1,entries=?,links=? "
                                 "WHERE id=? AND version=?", (name, len(links), payload, key, version))
            if changed.rowcount != 1:
                raise Conflict
            version += 1
        return dict(id=key, version=version, name=name, count=len(links))
