"""Reuse immutable IMAP metadata only for previously verified UID mappings."""
from datetime import UTC, datetime
import logging
from functools import partial
from typing import NamedTuple

from sqlalchemy import select

from src.db.archive_models import EmailMailbox, ExcludedMailbox
from src.mail.archive_delta import apply_delta
from src.mail.archive_workspace import MAX_LOCATIONS
from src.mail.mail_work import run_mail_work
from src.mail.folder_browse import FOLDER_WINDOW

logger = logging.getLogger(__name__)


class _Known(NamedTuple):
    message_id: str | None
    sent_at: datetime | None
    unread: bool
    email_id: int


class _OutsidePeriod(NamedTuple):
    """Only keep the stable UID and its latest flags, never the older header."""
    unread: bool
    message_id: None = None


def outside_period(since, headers, links, excluded, validity):
    if since is None:
        return set()
    skipped = set()
    for uid, header in headers.items():
        # A narrower import window must never detach an existing original.
        if uid in links or (validity, uid) in excluded:
            continue
        if isinstance(header, _OutsidePeriod) or header.received_at is None:
            skipped.add(uid)
            continue
        received = header.received_at
        if received.tzinfo:
            received = received.astimezone(UTC)
        if received.date() < since:
            skipped.add(uid)
    return skipped


class ArchiveHeaders:
    """One bounded generation per archive worker. Never cache bodies or subjects."""

    def __init__(self, identity, since=None):
        self.identity = identity
        self.since = since
        self.folders = {}
        self.checkpoints = {}
        self.rounds = {}
        self.remaining = MAX_LOCATIONS

    def forget(self, folder):
        # A writer can make us retry the same folder within one pass.
        for key in [key for key in self.folders if key[0] == folder.path]:
            self.remaining += len(self.folders.pop(key))
            self.checkpoints.pop(key, None)
            self.rounds.pop(key, None)

    def remember(self, folder, validity, headers, links, checkpoint=None, rounds=0, *, outside=()):
        if len(headers) > self.remaining or not headers and checkpoint is None:
            return
        # Keep neither transient drafts nor excluded messages in memory.
        # Oversized identifiers must be read again, never truncated or guessed.
        saved = {}
        for uid, h in headers.items():
            if uid in outside:
                # Restart checkpoints only contain verified DB mappings.
                # Reuse an old UID in memory for the same cutoff and epoch.
                saved[uid] = _OutsidePeriod(h.unread)
            elif uid in links and len(h.message_id or "") <= 512:
                saved[uid] = h if isinstance(h, _Known) else _Known(
                    h.message_id, h.sent_at, h.unread, links[uid].email_id,
                )
        key = folder.path, folder.wire_name, validity
        self.folders[key] = saved
        self.remaining -= len(saved)
        # Excluded, transient or truncated records cannot establish a full UID set.
        if (checkpoint and not outside and len(saved) == len(headers) and all(0 < uid < checkpoint[0] for uid in saved)):
            self.checkpoints[key] = checkpoint
            self.rounds[key] = rounds


async def _locations(session, path, validity, owner, excluded_paths):
    # COPYUID can change the UID and folder while keeping the same primary key.
    # Project fresh scalar rows, not ORM instances: a large folder should not
    # populate the identity map or force a second transaction just to discover
    # that there are no stale epochs. Only a complete scan may retire old UIDs.
    query = select(EmailMailbox.id, EmailMailbox.uid, EmailMailbox.email_id,
                   EmailMailbox.uid_validity, EmailMailbox.is_read).where(EmailMailbox.folder == path)
    links = {}
    stale_epoch = False
    stream = await session.stream(query.execution_options(yield_per=256))
    try:
        async for part in stream.partitions(256):
            for row in part:
                if row.uid_validity == validity:
                    links[row.uid] = row
                else:
                    stale_epoch = True
    finally:
        await stream.close()
    excluded = {}
    if path in excluded_paths:
        excluded = {(row.uid_validity, row.uid): row for row in await session.scalars(
            select(ExcludedMailbox).where(ExcludedMailbox.account == owner, ExcludedMailbox.folder == path)
        )}
    await session.commit()
    return links, excluded, stale_epoch


async def _incremental(client, known, flags, links, excluded, validity):
    headers = {}
    missing = []
    for uid, unread in flags.items():
        prior = known.get(uid)
        # Revalidate the exact persisted link before using its compact fields.
        if (validity, uid) in excluded:
            headers[uid] = _Known(None, None, unread, 0)
        elif isinstance(prior, _OutsidePeriod):
            if uid in links:
                missing.append(uid)
            else:
                headers[uid] = _OutsidePeriod(unread)
        elif prior is None or uid not in links or links[uid].email_id != prior.email_id:
            missing.append(uid)
        else:
            headers[uid] = prior if prior.unread == unread else prior._replace(unread=unread)
    for start in range(0, len(missing), FOLDER_WINDOW):
        batch = missing[start:start + FOLDER_WINDOW]
        fresh = await client.browse_folder_uid_headers(batch)
        if len(fresh) != len(batch) or {h.uid for h in fresh} != set(batch):
            raise ConnectionError("Incomplete archive UID headers")
        headers.update((h.uid, h) for h in fresh)
    if not getattr(client, "archive_selection_intact", True):
        raise ConnectionError("Archive selection changed")
    return headers, len(flags) - len(missing)


async def scan_headers(client, folder, validity, total, previous, session, owner, excluded_paths, scan):
    """Read the census before taking a DB connection for the folder's links."""
    key = folder.path, folder.wire_name, validity
    known = previous.folders.get(key) if previous else None
    checkpoint = previous.checkpoints.get(key) if previous else None
    current = getattr(client, "archive_checkpoint", None)
    mode = getattr(client, "archive_resync", None)
    rounds = 0
    if known is not None and total and getattr(client, "archive_selection_intact", True):
        try:
            # Recheck all UID flags periodically, even on a quiet server.
            flags = None
            if mode and checkpoint and current and previous.rounds.get(key, 0) < 60:
                try:
                    changes = []
                    if current[1] > checkpoint[1]:
                        changes = await client.archive_delta(checkpoint[1])
                    flags = await run_mail_work(partial(apply_delta, qresync=mode == "qresync"),
                                                known, checkpoint, current, total, changes)
                    rounds = previous.rounds.get(key, 0) + 1
                except ConnectionError:
                    # CONDSTORE alone cannot report expunged UIDs. Take a new
                    # observation and try the P1 census before fetching headers.
                    epoch, total = await client.examine_folder(folder)
                    if epoch != validity:
                        raise ConnectionError("Archive UID validity changed during delta retry") from None
            if flags is None:
                flags = await client.archive_uid_flags(total) if total else {}
            if len(flags) != total:
                raise ConnectionError("Incomplete archive flags")
            async with scan.writing(folder.path):
                links, excluded, stale_epoch = await _locations(session, folder.path, validity, owner, excluded_paths)
            headers, reused = await _incremental(client, known, flags, links, excluded, validity)
            return total, headers, links, excluded, reused, stale_epoch, rounds
        except ConnectionError:
            # Never combine a partial response with another observation.
            logger.info("Archive metadata unavailable, retrying full folder scan")
            epoch, total = await client.examine_folder(folder)
            if epoch != validity:
                raise ConnectionError("Archive UID validity changed during retry") from None
    rows = await client.all_folder_headers(total)
    headers = {h.uid: h for h in rows}
    if len(headers) != total or len(rows) != total or getattr(client, "archive_selection_changed", False):
        raise ConnectionError("Incomplete archive headers")
    async with scan.writing(folder.path):
        links, excluded, stale_epoch = await _locations(session, folder.path, validity, owner, excluded_paths)
    return total, headers, links, excluded, 0, stale_epoch, 0
