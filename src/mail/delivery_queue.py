"""Durable, owner-scoped SMTP scheduling on the existing compose state machine.

Only the transaction changing (version, grace/scheduled) to sending can call
SMTP. A crashed connection after that commit is ambiguous, never retryable.
"""
import asyncio
from datetime import UTC, datetime
from email.utils import formatdate
import hashlib
import json
import logging
import re

from fastapi import HTTPException
from sqlalchemy import select

from src.config import settings
from src.db import ComposeDraft
from src.mail import compose_service as service
from src.mail.message_marks import owner_key

log = logging.getLogger(__name__)
QUEUED = ("grace", "scheduled")
GRACE_SECONDS = 10
# A second app process may accept a job without sharing this process's wake event.
POLL_SECONDS = 5
active_claims = set()


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def identity(row):
    # Don't silently send saved mail through a different SMTP service or
    # change the envelope (including Bcc) after a configuration change.
    _, envelope = service.delivery_headers(row)
    data = [settings.smtp_host.casefold(), settings.smtp_port, settings.smtp_user,
            service.sender_address(), envelope]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def stamp_date(raw):
    # MIME content, attachments, Message-ID and References must remain intact.
    # Update only our own top-level Date header at actual dispatch.
    split = raw.find(b"\r\n\r\n")
    if split < 0:
        return raw
    headers = re.sub(rb"(?m)^Date: [^\r\n]*", b"Date: " + formatdate(usegmt=True).encode("ascii"),
                     raw[:split], count=1)
    return headers + raw[split:]


def pending_query():
    return select(ComposeDraft.id, ComposeDraft.scheduled_at).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.status.in_(QUEUED),
        ComposeDraft.scheduled_at.is_not(None),
    ).order_by(ComposeDraft.scheduled_at, ComposeDraft.id).limit(1)


async def deliver_due(sessions, archive_wakeup=None):
    """Dispatch at most one item, resolving competition before any SMTP I/O."""
    from src.api import compose

    async with sessions() as db:
        item = (await db.execute(pending_query().where(ComposeDraft.scheduled_at <= datetime.now(UTC)))).first()
        if not item:
            return False
        try:
            row = await compose.owned(db, item.id)
            if row.status not in QUEUED or utc(row.scheduled_at) > datetime.now(UTC):
                return False
            try:
                if not row.message_id or identity(row) != row.delivery_identity:
                    raise service.DeliveryRejected("Sender or envelope changed")
                _, recipients = service.delivery_headers(row)
            except (service.DeliveryRejected, service.ComposeError):
                await compose.transition(db, row, row.version, row.status, status="draft",
                                         message_id=None, outgoing=None, error="delivery_rejected")
                return True
            raw = await db.scalar(select(ComposeDraft.outgoing).where(
                ComposeDraft.owner == owner_key(), ComposeDraft.id == row.id,
                ComposeDraft.status == row.status, ComposeDraft.version == row.version))
            if not raw:
                await compose.transition(db, row, row.version, row.status, status="draft",
                                         message_id=None, outgoing=None, error="prepare_failed")
                return True
            raw = await asyncio.to_thread(stamp_date, raw)
            claim = (row.id, asyncio.current_task())
            active_claims.add(claim)
            try:
                await compose.submit_delivery(db, row, row.message_id, raw, recipients,
                                              row.source_archive_id, archive_wakeup)
            finally:
                active_claims.discard(claim)
            return True
        except HTTPException as exc:
            if exc.status_code not in (404, 409):
                raise
            # A different worker or browser won this exact version.
            return False


async def delivery_worker(sessions, wake, archive_wakeup=None, *, stop=None):
    """One bounded worker per app, with database coordination across processes."""
    while stop is None or not stop.is_set():
        wake.clear()
        timeout = POLL_SECONDS
        try:
            async with sessions() as db:
                head = (await db.execute(pending_query())).first()
            if head:
                seconds = (utc(head.scheduled_at) - datetime.now(UTC)).total_seconds()
                if stop is not None and stop.is_set():
                    return
                if seconds <= 0:
                    await deliver_due(sessions, archive_wakeup)
                    continue
                timeout = min(timeout, seconds)
        except Exception as exc:
            log.warning("Queued mail check deferred (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(wake.wait(), timeout=timeout)
        except TimeoutError:
            pass
