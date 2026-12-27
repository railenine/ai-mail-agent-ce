"""Recipient-specific waits tied to a confirmed SMTP Message-ID, never to a subject."""
import re
from datetime import UTC, datetime
from email.errors import MessageError
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, update

from src.config import settings
from src.db import Email
from src.db.followup import ReplyWait
from src.mail import compose_service as service
from src.mail.archive_attachments import ArchiveLimitExceeded, ArchiveUnavailable, read_verified_original
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.mail_work import run_mail_work
from src.mail.message_marks import batches, flag_values, owner_key


def validate_wait(row):
    """Allow partially edited drafts, but never silently submit a broken wait."""
    if not (row.wait_email or row.wait_date or row.wait_timezone):
        return
    if not row.wait_email or not row.wait_date:
        raise service.ComposeError(422, "Выберите адресата и дату напоминания.")
    try:
        zone = ZoneInfo(row.wait_timezone or "UTC")
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        raise service.ComposeError(422, "Проверьте часовой пояс напоминания.") from exc
    if row.wait_date < datetime.now(zone).date():
        raise service.ComposeError(422, "Выберите дату напоминания не раньше сегодняшней.")
    _, recipients = service.delivery_headers(row)
    address = service._address(row.wait_email)
    if len(address) > 320 or address.casefold() not in {addr.casefold() for addr in recipients}:
        raise service.ComposeError(422, "Выберите адресата из получателей этого письма.")


async def prepare_wait(db, row, message_id):
    if not row.wait_email:
        return None
    # Capture the lower bound *before* SMTP in case a reply arrives before
    # the Sent copy or while SMTP acceptance is being persisted.
    cursor = await db.scalar(select(func.max(Email.id)))
    return ReplyWait(message_id=message_id, owner=row.owner, recipient=service._address(row.wait_email),
                     remind_on=row.wait_date, timezone=row.wait_timezone or "UTC",
                     created_at=datetime.now(UTC), cursor=cursor or 0)


_AUTO_SUBJECT = re.compile(
    r"^(?:re:\s*)*(?:auto(?:matic)?[ -]?(?:reply|response)|out of (?:the )?office|"
    r"авто(?:матический\s*)?ответ|уведомление о прочтении|abwesenheitsnotiz|自动回复|自動回覆|自動返信)\b",
    re.IGNORECASE,
)


def _automatic(message):
    if any(str(value).partition(";")[0].strip().lower() != "no"
           for value in message.get_all("Auto-Submitted", [])):
        return True
    if any(header in message for header in ("X-Autoreply", "X-Autorespond", "X-Autoresponder")):
        return True
    return (message.get_content_type() == "multipart/report" or
            str(message.get("Return-Path", "")).strip() == "<>" or
            str(message.get("Precedence", "")).strip().lower() in {"bulk", "junk", "auto_reply"} or
            bool(_AUTO_SUBJECT.match(str(message.get("Subject", "")).strip())))


def _reply_headers(root, path):
    # The DB header index narrows candidates only. Always verify the original
    # before completing a wait, including a single unambiguous From address.
    try:
        msg = read_verified_original(root, path, preview=True).message
        authors = msg.get_all("From", [])
        if len(authors) != 1 or authors[0].defects or len(authors[0].addresses) != 1 or _automatic(msg):
            return None
        sender = service._address(authors[0].addresses[0].addr_spec).casefold()
        parents = {key for field in ("In-Reply-To", "References") for value in msg.get_all(field, [])
                   for key in re.findall(r"<[^<>\s]+>", str(value))}
        return sender, parents
    except (ArchiveUnavailable, ArchiveLimitExceeded, service.ComposeError, MessageError,
            ValueError, LookupError, AttributeError, IndexError, TypeError, RecursionError):
        return None


async def _link_sent(db, pending):
    changed = []
    for chunk in batches(pending):
        sent = await db.execute(select(Email.id, Email.message_id).where(
            Email.message_id.in_(chunk), Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None)))
        for email_id, mid in sent:
            # Only the winner of the first attach sets a flag. Preserve manual
            # status changes and never re-flag on each refresh.
            attached = await db.scalar(update(ReplyWait).where(
                ReplyWait.message_id == mid, ReplyWait.owner == owner_key(), ReplyWait.email_id.is_(None),
            ).values(email_id=email_id).returning(ReplyWait.message_id))
            if attached:
                await db.execute(update(Email).where(
                    Email.id == email_id, Email.follow_up.is_(None), Email.changed_at.is_(None),
                ).values(**flag_values(None, "todo")))
                changed.append(email_id)
    return changed


async def reconcile_waits(db, *, late_imports=(), storage_path=None):
    """Reconcile in bounded batches, shared by archive import and the panel.

    An IMAP monitor may allocate the row ID long before it has an original.
    The importer explicitly reports those IDs once its originals are durable.
    """
    owner = owner_key()
    pending = await db.scalars(select(ReplyWait.message_id).where(
        ReplyWait.owner == owner, ReplyWait.email_id.is_(None)))
    linked = await _link_sent(db, pending)
    if linked:
        await db.commit()
        for email_id in linked:
            workspace_archive.follow_up_changed(email_id)
        mail_events.changed()

    active = {r.message_id: r for r in await db.execute(select(
        ReplyWait.message_id, ReplyWait.recipient, ReplyWait.cursor,
    ).where(ReplyWait.owner == owner, ReplyWait.ended_at.is_(None)))}
    if not active:
        return
    start = min(r.cursor for r in active.values())
    query = select(Email.id, Email.message_id, Email.imap_identifiers, Email.raw_archive_path).where(
        Email.raw_archive_path.is_not(None))
    rows = (await db.execute(query.where(Email.id > start).order_by(Email.id).limit(256))).all()
    through = rows[-1].id if rows else start
    for chunk in batches(i for i in late_imports if i <= start):
        rows.extend(await db.execute(query.where(Email.id.in_(chunk))))
    if not rows:
        return
    await db.commit()  # No transaction or DB lock while reading verified MIME.
    matched = {}
    for row in rows:
        candidates = active.keys() & set(row.imap_identifiers or ())
        candidates.discard(row.message_id)
        if not candidates:
            continue
        result = await run_mail_work(_reply_headers, storage_path or settings.mail_storage_path,
                                     row.raw_archive_path)
        if not result:
            continue
        sender, parents = result
        for key in candidates & parents:
            if active[key].recipient.casefold() == sender:
                matched.setdefault(key, row.id)
    for key, email_id in matched.items():
        await db.execute(update(ReplyWait).where(
            ReplyWait.owner == owner, ReplyWait.message_id == key, ReplyWait.ended_at.is_(None),
        ).values(ended_at=datetime.now(UTC), reply_id=email_id))
    # Restrict to the wait snapshot: a concurrent send has its own lower bound.
    for chunk in batches(active):
        await db.execute(update(ReplyWait).where(
            ReplyWait.owner == owner, ReplyWait.message_id.in_(chunk),
            ReplyWait.ended_at.is_(None), ReplyWait.cursor < through,
        ).values(cursor=through))
    await db.commit()
    if matched:
        mail_events.changed()
