"""Owner's address suggestions from From, To and Cc in the local archive."""

import asyncio
from email.utils import getaddresses
from functools import lru_cache
from heapq import nsmallest
from time import monotonic

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import require_owner_session
from src.db import Email, EmailReaderHeaders, get_db
from src.mail.compose_service import ComposeError, _address
from src.mail.message_marks import owner_key

router = APIRouter(dependencies=[Depends(require_owner_session)])


@lru_cache(maxsize=2048)
def parse_header(header):
    addresses = []
    try:
        pairs = getaddresses([header])
    except (ValueError, IndexError, UnicodeError):
        return ()
    for name, value in pairs:
        try:
            address = _address(value)
        except ComposeError:
            continue
        addresses.append((" ".join(name.split()), address))
    return tuple(addresses)


def collect(rows, contacts):
    for sender, legacy, to, cc in rows:
        headers = [sender, *(to or []), *(cc or [])]
        if to is None or cc is None:
            headers.extend(legacy or [])
        seen = set()
        for header in headers:
            if not isinstance(header, str):
                continue
            for name, email in parse_header(header):
                key = email.casefold()
                if key in seen:
                    continue
                seen.add(key)
                previous = contacts.get(key)
                contacts[key] = (name or (previous[0] if previous else ""), email,
                                 1 + (previous[2] if previous else 0))


class ContactDirectory:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.key = None
        self.deadline = 0
        self.contacts = {}

    async def get(self, db):
        key = (db.get_bind(), owner_key(), await db.scalar(select(func.max(Email.id))))
        async with self.lock:
            if self.key == key and monotonic() < self.deadline:
                return self.contacts
            query = select(Email.sender, Email.recipients, EmailReaderHeaders.to_addresses,
                           EmailReaderHeaders.cc_addresses).outerjoin(EmailReaderHeaders).where(
                               Email.archive_trashed_at.is_(None)).order_by(Email.id)
            contacts = {}
            rows = await db.stream(query.execution_options(yield_per=512))
            try:
                async for batch in rows.partitions(512):
                    await asyncio.to_thread(collect, batch, contacts)
            finally:
                await rows.close()
            self.contacts, self.key, self.deadline = contacts, key, monotonic() + 60
            return contacts


directory = ContactDirectory()


@router.get("/recipient-suggestions")
async def suggest_recipients(q: str = Query(min_length=1, max_length=320), db: AsyncSession = Depends(get_db)):
    term = q.strip().casefold()
    if not term:
        return {"items": []}
    contacts = await directory.get(db)
    matches = (
        (not key.startswith(term), not name.casefold().startswith(term), -count, key, name, email)
        for key, (name, email, count) in contacts.items() if term in key or term in name.casefold()
    )
    return {"items": [{"name": name, "email": email} for *_, name, email in nsmallest(10, matches)]}
