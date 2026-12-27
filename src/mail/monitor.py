"""Email monitoring service with IMAP IDLE."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db import AsyncSessionLocal, EmailReaderHeaders
from src.db.models import Email, Thread
from src.mail.archive_purge import is_excluded, purge_lock
from src.mail.imap_client import IMAPClient
from src.mail.import_policy import read_import_policy
from src.mail.events import mail_events
from src.mail.folder_browse import topic_key
from src.mail.reader_headers import mail_date

logger = logging.getLogger(__name__)


def message_date(msg_data: Dict[str, Any]) -> datetime:
    """Date header as aware UTC, never later than now.

    Falls back to now(UTC) if the header is missing or unparseable.
    """
    now = datetime.now(UTC)
    parsed = mail_date(msg_data.get("date"))
    if not parsed:
        return now
    try:
        return min(parsed.astimezone(UTC), now)
    except (OverflowError, ValueError):
        return now


class EmailMonitor:
    """Monitors IMAP for new emails and processes them."""

    def __init__(
        self,
        imap_client: IMAPClient,
        *, archive_wakeup: asyncio.Event | None = None,
    ):
        self.imap = imap_client
        self._archive_wakeup = archive_wakeup
        self._inbox_changed = False
        self._running = False
        self._task: Optional[asyncio.Task] = None

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Start monitoring for new emails."""
        if self._running:
            logger.warning("Monitor already running")
            return

        self._running = True
        self._task = asyncio.create_task(self._monitor_loop())
        logger.info("Email monitor started")

    async def stop(self) -> None:
        """Stop monitoring."""
        self._running = False
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        logger.info("Email monitor stopped")

    async def _monitor_loop(self) -> None:
        """Main monitoring loop with reconnection logic."""
        backoff = 1  # Start with 1 second

        while self._running:
            try:
                # Connect to IMAP
                await self.imap.connect()
                mail_events.changed()
                # Fetch any existing unseen messages
                await self._check_new_messages()

                # Enter IDLE mode
                while self._running:
                    await self.imap.idle(
                        callback=self._check_new_messages,
                        on_change=self._on_inbox_change,
                        timeout=300,  # Periodic check also bounds silent outages.
                    )
                    backoff = 1

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Monitor error: %s", e, exc_info=True)
            finally:
                await self.imap.disconnect()

            if self._running:
                logger.info("Reconnecting in %d seconds", backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)

    def _on_inbox_change(self) -> None:
        self._inbox_changed = True
        mail_events.changed()

    def _wake_archive(self) -> None:
        self._inbox_changed = False
        if self._archive_wakeup is not None:
            self._archive_wakeup.set()

    async def _check_new_messages(self) -> None:
        """Fetch and process new messages."""
        if await asyncio.to_thread(read_import_policy, settings.mail_storage_path) is not None:
            # IDLE must not download every unseen INBOX message independently of
            # the selected folders, start date or a postponed first download.
            if self._inbox_changed:
                self._wake_archive()
            return
        messages = await self.imap.fetch_new_messages()
        for index, msg_data in enumerate(messages):
            # Give the monitor its normal first chance to persist the batch.
            await self._process_message(msg_data, wake_after_save=index + 1 == len(messages))
        if self._inbox_changed:
            # An EXPUNGE or an already-read delivery can yield no new rows.
            self._wake_archive()

    async def _process_message(self, msg_data: Dict[str, Any], *, wake_after_save=False) -> None:
        """Save a new message and its thread metadata together."""
        try:
            # The IDLE writer must not race a purge between checking the MIME
            # exclusion and committing the new row. No IMAP I/O under this lock.
            async with purge_lock, AsyncSessionLocal() as session:
                own_id = str(msg_data.get("message_id") or "")
                digest = msg_data.get("original_sha256")
                fallback = "sha256:" + digest if digest else ""
                message_id = own_id if own_id and len(own_id) <= 255 and "\x00" not in own_id else fallback
                # The archive worker may have stored this exact original under
                # its digest when a Message-ID was absent or reused.
                keys = [message_id, fallback] if fallback and fallback != message_id else [message_id]
                if await session.scalar(select(Email.id).where(Email.message_id.in_(keys))) is not None:
                    return
                if await is_excluded(session, digest, own_id):
                    return

                received_at = message_date(msg_data)

                # Find or create thread
                thread = await self._find_or_create_thread(
                    session,
                    message_at=received_at,
                    subject=msg_data.get("subject", ""),
                    sender=msg_data.get("sender", ""),
                    recipients=msg_data.get("recipients", []),
                    parents=msg_data.get("parents", []),
                )

                # Create email record
                email = Email(
                    message_id=message_id,
                    # Preserve explicit reply links while the archive worker has
                    # not yet replaced this provisional row's headers and MIME.
                    imap_identifiers=list(dict.fromkeys(
                        ref for ref in (msg_data.get("parents") or ()) if isinstance(ref, str) and "\x00" not in ref)),
                    thread_id=thread.id if thread else None,
                    subject=msg_data.get("subject", ""),
                    sender=msg_data.get("sender", ""),
                    recipients=msg_data.get("recipients", []),
                    body_text=msg_data.get("body_text", ""),
                    body_html=msg_data.get("body_html", ""),
                    received_at=received_at,
                    is_read=False,
                    is_archived=False,
                    attachments_metadata=msg_data.get("attachments", []),
                )

                session.add(email)
                if (headers := msg_data.get("reader_headers")) is not None:
                    await session.flush()
                    session.add(EmailReaderHeaders(
                        email_id=email.id, subject=headers.subject, original_sha256=digest,
                        to_addresses=headers.to_addresses, cc_addresses=headers.cc_addresses,
                    ))
                await session.commit()
                if wake_after_save:
                    self._wake_archive()
                mail_events.changed()
                logger.debug("Imported message into the mail database")

        except Exception as e:
            logger.error("Failed to process message: %s", e, exc_info=True)

    async def _find_or_create_thread(
        self,
        session: AsyncSession,
        subject: str,
        sender: str,
        recipients: list,
        parents: tuple | list = (),
        message_at: datetime | None = None,
    ) -> Optional[Thread]:
        """Prefer the nearest imported ancestor; use exact topic/address for roots."""
        now = message_at or datetime.now(UTC)
        thread = None
        if parents:
            rows = await session.execute(select(Email.message_id, Thread).join(Thread)
                                         .where(Email.message_id.in_(parents[-100:])))
            ancestors = dict(rows.all())
            thread = next((ancestors[p] for p in reversed(parents) if p in ancestors), None)
        topic = topic_key(subject, sender, None, ())
        normalized_subject = topic[0] if topic else subject.strip()
        if not thread and topic and not parents:
            rows = await session.execute(select(Thread, Email.sender, Email.subject).join(Email)
                                         .where(Thread.subject == normalized_subject).order_by(Thread.id.desc()))
            thread = next((t for t, address, title in rows
                           if topic_key(title or "", address, None, ()) == topic), None)
        if not thread and not normalized_subject:
            return None

        if thread:
            # Update thread metadata
            previous = thread.last_message_at
            if previous is not None and previous.tzinfo is None:
                previous = previous.replace(tzinfo=UTC)
            thread.last_message_at = max(previous, now) if previous else now
            thread.message_count += 1
            # Add new participants
            all_participants = set(thread.participants or [])
            all_participants.add(sender)
            all_participants.update(recipients)
            thread.participants = list(all_participants)
            return thread

        # Create new thread
        thread = Thread(
            subject=normalized_subject,
            participants=[sender] + recipients,
            first_message_at=now,
            last_message_at=now,
            message_count=1,
        )
        session.add(thread)
        await session.flush()
        return thread
