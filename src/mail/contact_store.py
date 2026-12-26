"""Persist only explicitly saved contact fields, scoped like the owner's glossary."""
import hashlib

from src.mail import context_store
from src.mail.message_marks import owner_key


class Conflict(Exception):
    pass


def profile(address, update=None):
    owner = owner_key()

    def version(n):
        return hashlib.sha256(f"{owner}:contact:{address}:{n}".encode()).hexdigest()

    with context_store._store(owner, write=update is not None) as db:
        row = (context_store._has_table(db, "contacts") and db.execute(
            "SELECT version, company, role, timezone FROM contacts WHERE address=?", (address,)
        ).fetchone())
        n, company, role, timezone = row or (0, "", "", "")
        if update is not None:
            if update["version"] != version(n):
                raise Conflict
            company, role, timezone = update["company"], update["role"], update["timezone"]
            n += 1
            db.execute("CREATE TABLE IF NOT EXISTS contacts (address TEXT PRIMARY KEY, version INTEGER NOT NULL,"
                       " company TEXT NOT NULL, role TEXT NOT NULL, timezone TEXT NOT NULL) WITHOUT ROWID")
            db.execute("INSERT OR REPLACE INTO contacts VALUES (?,?,?,?,?)", (address, n, company, role, timezone))
        return version(n), dict(company=company, role=role, timezone=timezone)
