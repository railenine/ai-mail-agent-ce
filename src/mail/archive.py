"""Synchronize full MIME originals into a private persistent volume."""

import asyncio
import hashlib
import logging
import os
import shutil
import re
from asyncio import to_thread
from collections import defaultdict
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlalchemy import and_, case, delete, func, select, text

from src.config import settings
from src.db import AsyncSessionLocal
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox, LiveMailMark
from src.mail.message_marks import account_key
from src.db.models import Email
from src.mail.archive_attachments import attachment_parts, download_ids, payload_is_downloadable
from src.mail.archive_purge import is_excluded, retry_purge_cleanup
from src.mail.archive_workspace import MAX_LOCATIONS, FolderCoverage, account, workspace_archive
from src.mail.events import mail_events
from src.mail.filing_filters import filed_inbox_copies
from src.mail.folders import is_observed_filing_folder
from src.mail.sync_preferences import read_sync

logger = logging.getLogger(__name__)
_SCAN_INTERVAL = 30.0
_MIN_SCAN_PAUSE = 2.0
archive_folder_lock = asyncio.Lock()
archive_status = {"state": "starting", "folders_archived": 0, "folders_total": 0,
                  "last_scan_at": None, "errors": 0}


def save_original(root, raw):
    return _save_original(root, raw, hashlib.sha256(raw).hexdigest())


def _save_original(root, raw, digest):
    path = Path(root).resolve() / digest[:2] / (digest + ".eml")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        reserve = read_sync(root).reserve_gb * 1024**3
        if shutil.disk_usage(path.parent).free < len(raw) + reserve:
            raise OSError("Insufficient free disk space for mail archive")
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(raw)
                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    return str(path), digest


def body(message, subtype):
    part = message.get_body(preferencelist=(subtype,))
    if part is None:
        return ""
    payload = part.get_payload(decode=True) or b""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace").replace("\x00", "")
    except LookupError:
        return payload.decode("utf-8", errors="replace").replace("\x00", "")


def attachment_name(value, index):
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(value or "attachment"))[:150].strip(" .")
    return f"{index:03d}-{name or 'attachment'}"


def save_attachment_index(message, raw, storage_path, email_id):
    part_ids = download_ids(message, raw)
    directory = Path(storage_path).resolve() / "attachments" / str(email_id)
    metadata = []
    for item in attachment_parts(message, bounded=False):
        payload = item.part.get_payload(decode=True)
        target = directory / attachment_name(item.part.get_filename(), item.walk_index)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(payload or b"")
        metadata.append({
            "filename": item.filename,
            "is_attachment": item.is_attachment,
            "content_type": item.part.get_content_type(),
            "size": len(payload or b""),
            "path": str(target),
            "download_part_id": item.part_id
            if item.part_id in part_ids and payload_is_downloadable(item.part, payload) else None,
        })
    return metadata


async def remember_folder(session, email_id, folder, is_read):
    # A single original can acquire another UID after COPY or a UIDVALIDITY change.
    await session.execute(text("""
        INSERT INTO archived_folder_memberships (email_id, folder, is_read)
        VALUES (:email_id, :folder, :is_read)
        ON CONFLICT (email_id, folder) DO UPDATE SET is_read = excluded.is_read
    """), {"email_id": email_id, "folder": folder, "is_read": is_read})


async def sync_imap_archive(client, session, storage_path):
    # The single worker and explicit archive MOVE requests share the same
    # location table. Never apply pre-MOVE observations after the filing command.
    async with archive_folder_lock:
        retry = await _sync_imap_archive(client, session, storage_path)
    if retry:
        # A MOVE landed between two EXAMINEs. Give queued user commands a turn
        # before re-reading; bound the retry when a mailbox is continuously busy.
        async with archive_folder_lock:
            await _sync_imap_archive(client, session, storage_path)


async def reconcile_folder_moves(session, folders, coverage, *, verify_earlier=None, filing_enabled=False):
    """Compare complete scans. A copy, an expunge or a mailbox reset alone isn't a MOVE."""
    location = EmailMailbox
    membership = ArchivedFolderMembership
    epoch = case((func.count() > 1, 0), else_=func.max(location.uid_validity))
    current = select(location.email_id, location.folder, epoch.label("epoch")).group_by(
        location.email_id, location.folder,
    ).subquery()
    other = membership.__table__.alias()
    previously_elsewhere = select(other.c.email_id).where(
        other.c.email_id == membership.email_id, other.c.folder != membership.folder,
        other.c.last_live_epoch.is_not(None),
    ).exists()
    changes = await session.execute(select(membership, current.c.epoch, previously_elsewhere).outerjoin(current, and_(
        membership.email_id == current.c.email_id, membership.folder == current.c.folder,
    )).where(membership.last_live_epoch.is_distinct_from(current.c.epoch)))
    by_email = defaultdict(list)
    for row, live_epoch, known_elsewhere in changes:
        by_email[row.email_id].append((row, row.last_live_epoch, live_epoch, known_elsewhere))

    filing_paths = {folder.path for folder in folders if is_observed_filing_folder(folder)}
    filed = await filed_inbox_copies(session, folders, coverage, by_email) if filing_enabled else []
    if verify_earlier:
        ambiguous = {path for member, destination in filed for path in (member.folder, destination)}
        for delta in by_email.values():
            if len(delta) == 1:
                row, before, after, known_elsewhere = delta[0]
                if row.folder in filing_paths and (
                    (before == coverage[row.folder].validity and after is None)
                    or (before is None and after and known_elsewhere)
                ):
                    ambiguous.add(row.folder)
        if ambiguous and not await verify_earlier(ambiguous, filing_paths):
            return None

    moved = False
    for delta in by_email.values():
        for row, _, after, _ in delta:
            row.last_live_epoch = after
        if len(delta) != 2:
            continue
        lost = next((row for row, before, after, _ in delta if after is None and row.folder in filing_paths
                     and before == coverage[row.folder].validity), None)
        gained = next((row for row, before, after, _ in delta if before is None and after
                       and row.folder in filing_paths), None)
        if lost is not None and gained is not None:
            # Only one old location vanished and one new location has this
            # identical saved MIME original. Other historical copies stay filed.
            await session.delete(lost)
            moved = True
    for inbox_member, _ in filed:
        await session.delete(inbox_member)
    return moved or bool(filed)


async def _sync_imap_archive(client, session, storage_path):
    await retry_purge_cleanup(session, storage_path)
    identity = account(session, storage_path, client)
    generation = workspace_archive.generation
    before_status = {k: v for k, v in archive_status.items() if k != "last_scan_at"}
    changed = False
    if settings.imap_move_enabled:
        move_enabled, folders = await client.discover_move_folders()
    else:
        move_enabled, folders = False, await client.list_folders()
    if not any(folder.selectable for folder in folders):
        raise ConnectionError("IMAP did not return any selectable folders")
    from src.mail.physical_folders import reconcile_folder_names
    conflicts = await reconcile_folder_names(session, folders)
    if session.dirty:
        await session.commit()
    folders = [folder for folder in folders if folder.path not in conflicts]
    paths = {folder.path for folder in folders if folder.selectable}
    complete = errors = 0
    coverage = {}
    next_uids = {}
    reported = {}
    owner = account_key()
    pending_marks = {(r.folder, r.epoch, r.uid): r for r in await session.scalars(
        select(LiveMailMark).where(LiveMailMark.account == owner))}
    excluded_paths = set(await session.scalars(select(ExcludedMailbox.folder).where(
        ExcludedMailbox.account == owner).distinct()))
    for folder in folders:
        if not folder.selectable:
            continue
        try:
            validity, total = await client.examine_folder(folder)
            next_uids[folder.path] = getattr(client, "last_examine_uidnext", None)
            headers = {h.uid: h for h in await client.all_folder_headers(total)}
            links = {link.uid: link for link in (await session.scalars(select(EmailMailbox).where(
                EmailMailbox.folder == folder.path, EmailMailbox.uid_validity == validity,
            ))).all()}
            excluded = {}
            if folder.path in excluded_paths:
                excluded = {(row.uid_validity, row.uid): row for row in await session.scalars(
                    select(ExcludedMailbox).where(ExcludedMailbox.account == owner, ExcludedMailbox.folder == folder.path)
                )}
            saved = 0
            for uid, header in sorted(headers.items(), reverse=True):
                # Count the live IMAP copy for coverage, but never fetch it
                # again while this exact UID and UIDVALIDITY remain valid.
                if skipped := excluded.get((validity, uid)):
                    if skipped.is_read != (not header.unread):
                        skipped.is_read = not header.unread
                        changed = True
                    saved += 1
                    continue
                link = links.get(uid)
                if link:
                    if len(reported) < MAX_LOCATIONS:
                        reported[link.email_id] = (header.message_id, header.sent_at)
                    if link.is_read != (not header.unread):
                        link.is_read = not header.unread
                        await remember_folder(session, link.email_id, folder.path, link.is_read)
                        changed = True
                    saved += 1
                    continue
                originals = dict(await client.fetch_folder_messages_full({uid}))
                if uid not in originals:
                    continue  # May have moved between FETCH commands. Retry next pass.
                raw = originals[uid]
                own_id = header.message_id or ""
                digest = (await asyncio.to_thread(hashlib.sha256, raw)).hexdigest()
                # A MOVE, COPY or mailbox reset can give the same MIME a new UID.
                # Resolve the exclusion before creating any files or archive rows.
                if await is_excluded(session, digest, own_id):
                    session.add(ExcludedMailbox(account=owner, folder=folder.path, uid_validity=validity,
                                                uid=uid, is_read=not header.unread))
                    changed = True
                    saved += 1
                    continue
                path, digest = await asyncio.to_thread(_save_original, storage_path, raw, digest)
                email = None
                usable_id = bool(own_id and len(own_id) <= 255 and "\x00" not in own_id)
                if usable_id:
                    email = await session.scalar(select(Email).where(Email.message_id == own_id))
                new_key = own_id if usable_id and email is None else "sha256:" + digest
                if email and email.raw_archive_path and email.raw_archive_path != path:
                    email = None  # Reused Message-ID must not overwrite a different original.
                if email is None:
                    key = "sha256:" + digest
                    email = await session.scalar(select(Email).where(Email.message_id == key))
                if email is None:
                    email = Email(message_id=new_key,
                        sender=header.sender.replace("\x00", "")[:255], subject=header.subject.replace("\x00", "")[:500],
                        received_at=header.received_at or datetime.now(UTC), is_read=not header.unread)
                    session.add(email)
                    # Attachment paths use the database-assigned ID.
                    await session.flush()
                if not email.raw_archive_path:
                    message = await asyncio.to_thread(BytesParser(policy=policy.default).parsebytes, raw)
                    email.raw_archive_path = path
                    email.imap_identifiers = [identifier for identifier in header.identifiers if "\x00" not in identifier]
                    email.body_text = body(message, "plain")
                    email.body_html = body(message, "html")
                    email.recipients = [str(value).replace("\x00", "") for name in ("To", "Cc")
                                        for value in message.get_all(name, [])]
                    email.received_at = header.received_at or email.received_at or datetime.now(UTC)
                    email.attachments_metadata = await asyncio.to_thread(
                        save_attachment_index, message, raw, storage_path, email.id,
                    )
                await session.flush()
                if len(reported) < MAX_LOCATIONS:
                    reported[email.id] = (header.message_id, header.sent_at)
                pending = pending_marks.pop((folder.path, validity, uid), None)
                if pending:
                    if pending.is_favorite:
                        email.is_favorite = True
                    if pending.follow_up:
                        email.follow_up = pending.follow_up
                    await session.delete(pending)
                await remember_folder(session, email.id, folder.path, not header.unread)
                session.add(EmailMailbox(email_id=email.id, folder=folder.path, uid=uid, uid_validity=validity,
                                         is_read=not header.unread, last_seen_at=datetime.now(UTC)))
                await session.commit()
                saved += 1
                changed = True
                mail_events.changed()
            # Sequence numbers can shift during enumeration. Remove stale links only
            # after a complete header scan. Keep archived originals on disk.
            if len(headers) == total:
                # Only a complete, successful scan may retire a vanished live locator.
                for (epoch, uid), skipped in excluded.items():
                    if epoch != validity or uid not in headers:
                        await session.delete(skipped)
                        changed = True
                for key in list(pending_marks):
                    if key[0] == folder.path and (key[1] != validity or key[2] not in headers):
                        await session.delete(pending_marks.pop(key))
                stale = [link.id for uid, link in links.items() if uid not in headers]
                if stale:
                    changed = True
                    for start in range(0, len(stale), 500):
                        await session.execute(delete(EmailMailbox).where(EmailMailbox.id.in_(stale[start:start + 500])))
                previous_epochs = await session.execute(delete(EmailMailbox).where(
                    EmailMailbox.folder == folder.path, EmailMailbox.uid_validity != validity))
                changed |= previous_epochs.rowcount > 0
            await session.commit()
            if saved == total and len(headers) == total:
                complete += 1
                coverage[folder.path] = FolderCoverage.from_headers(validity, headers)
            logger.info("Archived folder %s: %d/%d messages", folder.path, saved, total)
        except Exception as exc:
            await session.rollback()
            errors += 1
            logger.warning("Archive folder synchronization failed (%s)", type(exc).__name__)
        if archive_status["last_scan_at"] is None:
            archive_status.update(folders_archived=complete, folders_total=len(paths), errors=errors)
    if excluded_paths - paths:
        removed = await session.execute(delete(ExcludedMailbox).where(
            ExcludedMailbox.account == owner, ExcludedMailbox.folder.not_in(paths)))
        changed |= removed.rowcount > 0
    removed_folders = await session.execute(delete(EmailMailbox).where(EmailMailbox.folder.not_in(paths)))
    changed |= removed_folders.rowcount > 0
    await session.commit()
    async def verify_earlier(ambiguous, filing_paths):
        # Only earlier observations can miss the other half of an atomic MOVE.
        # Deduplicate checks when several originals moved during the same pass.
        last = max(i for i, folder in enumerate(folders) if folder.path in ambiguous)
        for folder in folders[:last]:
            if folder.path not in filing_paths:
                continue
            seen = coverage[folder.path]
            validity, total = await client.examine_folder(folder)
            if validity != seen.validity or total != seen.total:
                return False
            next_uid = getattr(client, "last_examine_uidnext", None)
            if next_uid is not None and next_uids[folder.path] is not None:
                if next_uid != next_uids[folder.path]:
                    return False
            else:
                headers = {h.uid: h for h in await client.all_folder_headers(total)}
                if FolderCoverage.from_headers(validity, headers) != seen:
                    return False
        return True

    retry = False
    if not errors and complete == len(paths):
        moved = await reconcile_folder_moves(session, folders, coverage, verify_earlier=verify_earlier,
                                            filing_enabled=move_enabled and settings.imap_move_enabled and not conflicts)
        retry = moved is None
        if retry:
            # Only the comparison SELECT is open. Release its read transaction
            # before yielding the filing lock, including on SQLite.
            await session.rollback()
            complete -= 1
        else:
            changed |= moved
            await session.commit()
            changed |= await workspace_archive.publish(session, identity, generation, folders, move_enabled, coverage,
                                                       reported, membership_changed=moved)
    state = "error" if errors else "starting" if complete != len(paths) else "folder_conflict" if conflicts else "ready"
    archive_status.update(state=state, folders_archived=complete, folders_total=len(paths) + len(conflicts), errors=errors,
                          last_scan_at=datetime.now(UTC))
    if changed or any(archive_status[k] != value for k, value in before_status.items()):
        mail_events.changed()
    logger.info("IMAP archive scan finished for %d selectable folders", len(paths))
    return retry


async def archive_worker(client, storage_path, wakeup=None, *, filing_ready=None, settings_changed=None):
    wakeup = wakeup if wakeup is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    while True:
        wakeup.clear()
        if settings_changed is not None:
            settings_changed.clear()
        interval = _SCAN_INTERVAL
        try:
            preferences = await to_thread(read_sync, storage_path)
            if "interval_seconds" in preferences.model_fields_set:
                interval = preferences.interval_seconds
            deadline = loop.time() + interval
            await client.connect(select_mailbox=False)
            async with AsyncSessionLocal() as session:
                await sync_imap_archive(client, session, storage_path)
                if filing_ready is not None and archive_status["state"] in ("ready", "folder_conflict"):
                    filing_ready.set()
        except Exception as exc:
            changed = archive_status["state"] != "error" or archive_status["errors"] != 1
            archive_status.update(state="error", errors=1)
            if changed:
                mail_events.changed()
            logger.warning("Archive synchronization failed (%s)", type(exc).__name__)
        finally:
            await client.disconnect()
        if archive_status["state"] == "error":
            # Only an owner correction should bypass the retry delay. Repeated
            # IMAP notifications must not spin the worker on an unhealthy disk.
            if settings_changed is None:
                await asyncio.sleep(interval)
            else:
                try:
                    await asyncio.wait_for(settings_changed.wait(), timeout=interval)
                except TimeoutError:
                    pass
            continue
        # Coalesce bursts, including notifications received during this scan.
        await asyncio.sleep(_MIN_SCAN_PAUSE)
        remaining = deadline - loop.time()
        if remaining > 0:
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=remaining)
            except TimeoutError:
                pass
