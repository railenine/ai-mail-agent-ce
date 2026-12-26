"""D8. Contact information is local to the authenticated mailbox, never an address-book sync."""
import asyncio
from datetime import UTC
from heapq import nsmallest
import re
import sqlite3
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, Field, StringConstraints
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import Input, require_owner_session
from src.api.mail_settings import Revision, private
from src.api.recipient_suggestions import collect, parse_header
from src.api.workspace import MoveRoute
from src.db import Email, EmailReaderHeaders, get_db
from src.mail import contact_store
from src.mail.archive_workspace import message_read_locations
from src.mail.chinese_quotes import ORIGINAL_DIVIDER
from src.mail.compose_service import ComposeError, _address
from src.mail.archive_threads import _html_text
from src.mail.html_folds import _ATTRIBUTION, _SIGNOFF
from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import single_line
from src.mail.translation_body import _mail_header

router = APIRouter(prefix="/contacts", route_class=MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])
LIMIT = 1000


def _mailbox(value):
    try:
        return _address(value)
    except ComposeError as exc:
        raise ValueError("Invalid address") from exc


class Search(Input):
    q: Annotated[str, Field(max_length=320), AfterValidator(single_line)] = ""


class Contact(Input):
    email: Annotated[str, Field(min_length=3, max_length=320), AfterValidator(_mailbox)]


Label = Annotated[str, StringConstraints(strip_whitespace=True, max_length=160), AfterValidator(single_line)]


class Profile(Input):
    company: Label
    role: Label
    timezone: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100), AfterValidator(single_line)]


class Update(Contact, Profile):
    version: Revision


def _visible():
    return Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None)


def _headers(*columns):
    return select(*columns, Email.sender, Email.recipients, EmailReaderHeaders.to_addresses,
                  EmailReaderHeaders.cc_addresses).outerjoin(EmailReaderHeaders).where(*_visible())


class Directory:
    """Reuse header parsing across keystrokes, but invalidate even on a single move to trash."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.key = None
        self.expires = 0

    async def get(self, db):
        async with self.lock:
            ids = frozenset(await db.scalars(select(Email.id).where(*_visible())))
            key = (db.get_bind(), owner_key(), ids)
            if key == self.key and monotonic() < self.expires:
                return self.items
            items = {}
            rows = await db.stream(_headers().order_by(Email.id).execution_options(yield_per=512))
            try:
                async for batch in rows.partitions(512):
                    await asyncio.to_thread(collect, batch, items)
            finally:
                await rows.close()
            self.key, self.items, self.expires = key, items, monotonic()+60
            return items


_directory = Directory()


@router.post("/search")
async def search(body: Search, db: AsyncSession = Depends(get_db)):
    contacts = await _directory.get(db)
    term = body.q.strip().casefold()
    ranked = ((not key.startswith(term), not name.casefold().startswith(term), -count, key, name, email)
              for key, (name, email, count) in contacts.items() if term in key or term in name.casefold())
    return {"items": [{"name": name, "email": email} for *_, name, email in nsmallest(30, ranked)]}


def _matches(rows, key):
    # A display name, an address substring and a Bcc must never qualify as a match.
    for row in rows:
        sender = [name for name, address in parse_header(row.sender) if address.casefold() == key]
        if sender:
            yield row, sender[0], True
            continue
        headers = [*(row.to_addresses or []), *(row.cc_addresses or [])]
        if row.to_addresses is None or row.cc_addresses is None:
            headers.extend(row.recipients or [])
        name = next((name for value in headers if isinstance(value, str)
                     for name, address in parse_header(value) if address.casefold() == key), None)
        if name is not None:
            yield row, name, False


async def _messages(db, email):
    stmt = _headers(
        Email.id, Email.received_at, Email.follow_up,
        func.substr(func.coalesce(EmailReaderHeaders.subject, Email.subject, ""), 1, 1000).label("subject")
    )
    # SQL prunes candidate headers only. Check parsed mailbox identities in Python,
    # including IDN domains and quoted local parts escaped by JSON serialization.
    local = email.rpartition("@")[0]
    if re.fullmatch(r"[a-zA-Z0-9._%+-]+", local):
        stmt = stmt.where(or_(*(cast(c, String).icontains(local+"@", autoescape=True)
                                for c in (Email.sender, Email.recipients, EmailReaderHeaders.to_addresses,
                                          EmailReaderHeaders.cc_addresses))))
    stmt = stmt.order_by(Email.received_at.desc(), Email.id.desc())
    stream = await db.stream(stmt.execution_options(yield_per=256))
    matches = []
    try:
        async for part in stream.partitions(256):
            matches.extend(await asyncio.to_thread(lambda: list(_matches(part, email.casefold()))))
            if len(matches) > LIMIT:
                break
    finally:
        await stream.close()
    if not matches:
        raise HTTPException(404, "Адрес не найден в архиве.")
    return matches[:LIMIT], len(matches) > LIMIT


_FIELDS = {
    "company": r"компания|организация|company|organization|公司(?:名称)?",
    "role": r"должность|роль|role|job title|position|title|职位|职务",
    "timezone": r"часовой пояс|time ?zone|时区",
}
_LABELS = {k: re.compile(r"^(?:" + label + r")\s*[:：]\s*(.+)$", re.I) for k, label in _FIELDS.items()}
_COMPANY = re.compile(r"^(?:(?:ООО|АО|ПАО|ИП)\s+\S.+|.+(?:\b(?:inc|corp|ltd|llc|gmbh)\.?|有限公司))$", re.I)
_ROLE = re.compile(r"(?:\b(manager|director|engineer|officer|ceo|cto|cmo|менеджер|директор|руководитель|специалист)\b|经理|总监)", re.I)
_ZONE = re.compile(r"\b(?:UTC|GMT)\s*[+-]\s*(?:1[0-4]|[0-9])(?::[0-5]\d)?\b", re.I)


def _signature(text, email):
    # Stop at the first attribution or reply delimiter. Never mine the previous
    # author's signature or infer a time zone from an address or sending time.
    lines = [" ".join(s.split()) for s in text.splitlines() if s.strip()]
    start = None
    for i, line in enumerate(lines):
        if line.startswith(">") or ORIGINAL_DIVIDER.fullmatch(line) or _ATTRIBUTION.fullmatch(line) or _mail_header(lines, i):
            lines = lines[:i]
            break
        if line == "--" or _SIGNOFF.fullmatch(line):
            start = i+1
    if start is None:
        # Without a sign-off, require the sender's exact address in the footer.
        if not any(re.search(r"(?<![\w.%+\-])" + re.escape(email) + r"(?![\w.\-])", line, re.I)
                   for line in lines[-8:]):
            return None
        start = max(0, len(lines)-8)
    values = {}
    evidence = []
    for line in lines[start:start+12]:
        if len(line) > 180:
            continue
        found = {}
        for field, regex in _LABELS.items():
            match = regex.fullmatch(line)
            if match:
                found[field] = match[1]
        if not found:
            if _COMPANY.fullmatch(line):
                found["company"] = line
            elif _ROLE.search(line) and len(line.split()) <= 8 and "@" not in line:
                found["role"] = line
            zone = _ZONE.search(line)
            if zone:
                found["timezone"] = zone.group()
        if found:
            evidence.append(line)
            values.update(found)
    if values:
        try:
            return dict(quote="\n".join(evidence), **Profile(**{k: values.get(k, "") for k in _FIELDS}).model_dump())
        except ValueError:
            pass
    return None


async def _suggestion(db, matches, email):
    ids = [row.id for row, _, sender in matches if sender][:4]
    if not ids:
        return None
    candidates = (await db.execute(select(
        Email.id, func.substr(Email.body_text, 1, 12000), func.substr(Email.body_html, 1, 24000)
    ).where(*_visible(), Email.id.in_(ids)).order_by(Email.received_at.desc(), Email.id.desc()))).all()

    def find():
        for mid, text, html in candidates:
            raw = text if text and text.strip() else _html_text(html or "")[0]
            match = _signature(raw, email)
            if match:
                return dict(id=mid, **match)
        return None

    return await asyncio.to_thread(find)


async def _card(contact, db, update=None):
    rows, partial = await _messages(db, contact.email)
    ids = [row.id for row, _, _ in rows]
    locations, _ = await message_read_locations(db, ids)
    # A purge or a trash operation can race the two archive reads. Never
    # retain or save a suggestion from a letter that has since disappeared.
    suggestion = await _suggestion(db, rows, contact.email)
    count = await db.scalar(select(func.count(Email.id)).where(*_visible(), Email.id.in_(ids)))
    if count != len(ids) or len(locations) != len(ids):
        raise HTTPException(409, "Состав переписки изменился. Откройте карточку заново.")
    messages = []
    for row, _, _ in rows:
        received = row.received_at
        stamp = received if received.tzinfo else received.replace(tzinfo=UTC)
        messages.append(dict(id=row.id, subject=row.subject, sender=row.sender, date=stamp,
                             folder=locations[row.id].folder or "", status=row.follow_up))
    try:
        version, profile = await asyncio.to_thread(contact_store.profile, contact.email.casefold(), update)
    except contact_store.Conflict:
        raise HTTPException(409, "Контакт изменился. Откройте карточку заново.") from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, "Данные контакта временно недоступны.") from None
    return dict(email=contact.email, name=next((name for _, name, _ in rows if name), ""),
                version=version, **profile, suggestion=suggestion, messages=messages,
                partial=partial, last_contact=messages[0]["date"])


@router.post("/detail")
async def detail(contact: Contact, db: AsyncSession = Depends(get_db)):
    return await _card(contact, db)


@router.post("/save")
async def save(contact: Update, db: AsyncSession = Depends(get_db)):
    return await _card(contact, db, contact.model_dump(exclude={"email"}))
