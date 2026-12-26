"""Owner-managed facts alongside the private learning store, independent of chat logs."""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.mail import hermes_learning as learning
from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import single_line

LIMIT = 48
LENGTH = 300
LESSON_LIMIT = 12
SCOPES = ("chat", "summary", "draft", "translate")
KINDS = ("success", "correction")
CONTACT_OR_SECRET = re.compile(
    r"https?://|\S+@\S+|(?<!\w)\+?\d[\d ().-]{8,}\d|\b(?:otp|pin|totp|cvv|bearer|secret|токен|пин-код)\b"
    r"|\b(?:[a-z0-9_-]{30,})\b", re.I)


def checked(value):
    text = single_line(value).strip()
    if (not text or len(text) > LENGTH or any(rule.search(text) for rule in
            (learning.PRIVATE, learning.PERSONAL, learning.SENSITIVE, CONTACT_OR_SECRET))):
        raise ValueError("Invalid working fact")
    return text


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action: Literal["add", "edit", "delete"]
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    id: str | None = Field(default=None, pattern=r"^([a-f0-9]{32}|[a-f0-9]{64})$")
    text: str | None = Field(default=None, max_length=LENGTH)

    @model_validator(mode="after")
    def fields(self):
        if (self.id is None) != (self.action == "add") or (self.text is None) != (self.action == "delete"):
            raise ValueError("Ambiguous change")
        if self.text is not None:
            self.text = checked(self.text)
        return self


class Conflict(Exception):
    pass


class InvalidChange(Exception):
    pass


def _facts(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_facts'").fetchone():
        return []
    rows = db.execute("SELECT id,source,body FROM work_facts ORDER BY rowid DESC LIMIT ?", (LIMIT+1,)).fetchall()
    if len(rows) > LIMIT:
        raise ValueError("Invalid memory store")
    return [dict(id=key, source=source, text=checked(text)) for key, source, text in rows]


def confirmed_context():
    """Only explicit owner text, with no row IDs, observation evidence or other metadata."""
    try:
        with closing(learning._connect(readonly=True)) as db:
            return [item["text"] for item in _facts(db)]
    except (OSError, sqlite3.Error, ValueError):
        return []


def _lessons(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_lessons'").fetchone():
        return []
    rows = db.execute("SELECT id,source,scope,body FROM work_lessons ORDER BY rowid DESC LIMIT ?",
                      (LESSON_LIMIT * len(SCOPES) + 1,)).fetchall()
    if (any(source not in KINDS or scope not in SCOPES for _, source, scope, _ in rows)
            or any(sum(row[2] == scope for row in rows) > LESSON_LIMIT for scope in SCOPES)):
        raise ValueError("Invalid lesson store")
    return [dict(id=key, source=source, scope=scope, text=checked(text))
            for key, source, scope, text in rows]


def task_lessons(scope):
    """Only rules confirmed for this operation. No past answers, feedback or mailbox IDs."""
    try:
        with closing(learning._connect(readonly=True)) as db:
            return [item["text"] for item in _lessons(db) if item["scope"] == scope]
    except (OSError, sqlite3.Error, ValueError):
        return []


def _normalized(text):
    return " ".join(text.casefold().split())


def save_lesson(scope, kind, text):
    if scope not in SCOPES or kind not in KINDS:
        raise InvalidChange()
    text = checked(text)
    with closing(learning._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        previous = [item for item in _lessons(db) if item["scope"] == scope]
        if len(previous) >= LESSON_LIMIT or any(
                _normalized(item["text"]) == _normalized(text) for item in previous):
            raise InvalidChange()
        db.execute("CREATE TABLE IF NOT EXISTS work_lessons (id TEXT PRIMARY KEY, source TEXT NOT NULL, "
                   "scope TEXT NOT NULL, body TEXT NOT NULL)")
        key = uuid4().hex
        db.execute("INSERT INTO work_lessons VALUES (?,?,?,?)", (key, kind, scope, text))
        return dict(id=key, scope=scope)


def _snapshot(db):
    items = _lessons(db) + _facts(db) if db else []
    observed = {}
    if db:
        for term, process in learning.associations(db):
            key = learning.association_id(term, process)
            observed[key] = (term, process)
            items.append(dict(id=key, source="observed", text=f"{term} — {learning.PROCESSES[process]}"))
    revision = hashlib.sha256(json.dumps([owner_key(), items]).encode()).hexdigest()
    return dict(items=items, revision=revision, limit=LIMIT, max_length=LENGTH,
                lesson_limit=LESSON_LIMIT), observed


def read():
    try:
        db = learning._connect(readonly=True)
    except FileNotFoundError:
        return _snapshot(None)[0]
    with closing(db), db:
        db.execute("BEGIN")
        return _snapshot(db)[0]


def update(change):
    # Share the worker's write transaction boundary. Do not initialize the
    # learning cursors here, even if an owner adds facts before first sync.
    with closing(learning._connect()) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("BEGIN IMMEDIATE")
        state, observed = _snapshot(db)
        target = next((i for i in state["items"] if i["id"] == change.id), None)
        if state["revision"] != change.revision or (change.id and not target):
            raise Conflict()
        if target and "scope" in target:
            if change.action == "delete":
                db.execute("DELETE FROM work_lessons WHERE id=?", (change.id,))
            else:
                if any(i["id"] != change.id and i.get("scope") == target["scope"] and
                       _normalized(i["text"]) == _normalized(change.text) for i in state["items"]):
                    raise InvalidChange()
                # Reconfirming an older rule makes it the newest preference.
                db.execute("DELETE FROM work_lessons WHERE id=?", (change.id,))
                db.execute("INSERT INTO work_lessons VALUES (?,?,?,?)",
                           (change.id, target["source"], target["scope"], change.text))
            return _snapshot(db)[0]
        items = [i for i in state["items"] if "scope" not in i]
        automatic = change.id in observed
        if change.action != "delete":
            if ((automatic or change.action == "add") and len(items) - len(observed) >= LIMIT
                    or any(i["id"] != change.id and i["text"].casefold() == change.text.casefold() for i in items)):
                raise InvalidChange()
        db.execute("CREATE TABLE IF NOT EXISTS work_facts (id TEXT PRIMARY KEY, "
                   "source TEXT NOT NULL CHECK(source IN ('owner','corrected')), body TEXT NOT NULL)")
        if automatic:
            learning.ensure_exclusions(db)
            db.execute("INSERT INTO forgotten_associations VALUES (?)", (change.id,))
            db.execute("DELETE FROM evidence WHERE term=? AND process=?", observed[change.id])
        if change.action == "delete":
            if not automatic:
                db.execute("DELETE FROM work_facts WHERE id=?", (change.id,))
        elif automatic or change.action == "add":
            db.execute("INSERT INTO work_facts VALUES (?,?,?)",
                       (uuid4().hex, "corrected" if automatic else "owner", change.text))
        else:
            db.execute("UPDATE work_facts SET body=? WHERE id=?", (change.text, change.id))
        return _snapshot(db)[0]
