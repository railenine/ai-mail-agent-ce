"""Synchronize full MIME originals into a private persistent volume."""

import asyncio
import errno
import hashlib
import logging
import os
import shutil
import re
from asyncio import to_thread
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import NamedTemporaryFile

from sqlalchemy import and_, case, delete, func, select, text, update

from src.config import settings
from src.db import AsyncSessionLocal
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox, LiveMailMark
from src.mail.mail_work import run_mail_work
from src.mail.message_marks import account_key, promote_flag
from src.db.models import Email
from src.mail.archive_attachments import attachment_parts, download_ids, payload_is_downloadable
from src.mail.archive_checkpoints import load_checkpoints, save_checkpoints
from src.mail.archive_guard import ScanConflict, archive_folder_lock
from src.mail.archive_headers import ArchiveHeaders, outside_period, scan_headers
from src.mail.archive_purge import is_excluded, retry_purge_cleanup
from src.mail.archive_workspace import MAX_LOCATIONS, FolderCoverage, account, workspace_archive
from src.mail.events import mail_events
from src.mail.filing_filters import filed_inbox_copies
from src.mail.folders import is_observed_filing_folder
from src.mail.import_policy import read_import_policy
from src.mail.sync_preferences import read_sync

logger = logging.getLogger(__name__)
_SCAN_INTERVAL = 30.0
_MIN_SCAN_PAUSE = 2.0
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
            raise OSError(errno.ENOSPC, "Insufficient free disk space for mail archive")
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


def _decoded_parts(message, raw, *, consume=False):
    part_ids = download_ids(message, raw)
    original_digest = None
    for item in attachment_parts(message, bounded=False):
        if original_digest is None:
            original_digest = hashlib.sha256(raw).hexdigest()
        payload = item.part.get_payload(decode=True)
        yield attachment_name(item.part.get_filename(), item.walk_index), payload or b"", {
            "filename": item.filename,
            "original_sha256": original_digest,
            "is_attachment": item.is_attachment,
            "content_type": item.part.get_content_type(),
            "size": len(payload or b""),
            "download_part_id": item.part_id
            if item.part_id in part_ids and payload_is_downloadable(item.part, payload) else None,
        }
        if consume and not item.part.is_multipart():
            # The worker owns this parse tree. Drop encoded data before
            # decoding the next part, including on oversized originals.
            item.part.set_payload("")


def _write_parts(parts, storage_path, email_id):
    directory = Path(storage_path).resolve() / "attachments" / str(email_id)
    metadata = []
    for name, payload, fields in parts:
        target = directory / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(payload)
        metadata.append(dict(fields, path=str(target)))
    return metadata


def save_attachment_index(message, raw, storage_path, email_id):
    return _write_parts(_decoded_parts(message, raw), storage_path, email_id)


def _decode_original(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    recipients = [str(value).replace("\x00", "") for name in ("To", "Cc")
                  for value in message.get_all(name, [])]
    plain, html = body(message, "plain"), body(message, "html")
    parts = list(_decoded_parts(message, raw, consume=True))
    return plain, html, recipients, parts


def _prepare_import(storage_path, raw):
    digest = hashlib.sha256(raw).hexdigest()
    path = Path(storage_path).resolve() / digest[:2] / (digest + ".eml")
    # Existing originals are normally MOVE/COPY. Defer parsing to the rare
    # case in which the file exists but the DB record has not been filled.
    if path.exists():
        return digest, None
    try:
        return digest, _decode_original(raw)
    except Exception as exc:
        # Purged items must remain skippable even if their MIME is invalid.
        return digest, exc.with_traceback(None)


_MEMBERSHIP = text("""
    INSERT INTO archived_folder_memberships (email_id, folder, is_read)
    VALUES (:email_id, :folder, :is_read)
    ON CONFLICT (email_id, folder) DO UPDATE SET is_read = excluded.is_read
""")


async def remember_folder(session, email_id, folder, is_read):
    # A single original can acquire another UID after COPY or a UIDVALIDITY change.
    await session.execute(_MEMBERSHIP, {"email_id": email_id, "folder": folder, "is_read": is_read})


async def _flush_flags(session, folder, changes):
    # Keep one atomic folder transaction and the original UID order for copies
    # that share an archive membership. Bound statement sizes on both databases.
    for seen in (False, True):
        ids = [row.id for row, value in changes if value == seen]
        if ids:
            await session.execute(update(EmailMailbox).where(EmailMailbox.id.in_(ids)).values(is_read=seen))
    if changes:
        await session.execute(_MEMBERSHIP, [
            {"email_id": row.email_id, "folder": folder, "is_read": value} for row, value in changes
        ])


async def sync_imap_archive(client, session, storage_path):
    # Bound retries for catalog changes, ambiguous moves and busy mailboxes.
    for _ in range(2):
        async with archive_folder_lock.scanning() as scan:
            try:
                retry, reason = await _sync_imap_archive(client, session, storage_path, scan)
                if not retry:
                    archive_folder_lock.filing_ready = archive_status["state"] in ("ready", "folder_conflict")
                    return reason
            except ScanConflict:
                await session.rollback()
                session.expire_all()
                logger.info("Archive changed during scan, discarding unverified observations")
    return "incomplete"


async def reconcile_folder_moves(session, folders, coverage, *, scan, verify_earlier, filing_enabled):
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
        # No writes yet. Release the read transaction before network verification.
        await session.commit()
        if ambiguous and not await verify_earlier(ambiguous, filing_paths):
            return None

    async with scan.writing():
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
        await session.commit()
        return moved or bool(filed)


async def _sync_imap_archive(client, session, storage_path, scan):
    identity = account(session, storage_path, client)
    selection = await asyncio.to_thread(read_import_policy, storage_path)
    since = selection.since if selection else None
    # The worker reconnects each pass using the same client. Keep only the
    # last successful set of folder observations for this exact account.
    mode = getattr(client, "archive_resync", None)
    previous = getattr(client, "_archive_headers", None)
    if not isinstance(previous, ArchiveHeaders) or previous.identity != identity or previous.since != since:
        try:
            previous = await run_mail_work(load_checkpoints, identity) if mode else None
        except ConnectionError:
            previous = None
    cache = ArchiveHeaders(identity, since) if hasattr(client, "archive_uid_flags") else None
    before_status = {k: v for k, v in archive_status.items() if k != "last_scan_at"}
    changed = False
    if settings.imap_move_enabled:
        move_enabled, folders = await client.discover_move_folders()
    else:
        move_enabled, folders = False, await client.list_folders()
    if not any(folder.selectable for folder in folders):
        raise ConnectionError("IMAP did not return any selectable folders")
    from src.mail.physical_folders import reconcile_folder_names
    async with scan.writing():
        await retry_purge_cleanup(session, storage_path)
        conflicts = await reconcile_folder_names(session, folders)
        owner = account_key()
        excluded_paths = set(await session.scalars(select(ExcludedMailbox.folder).where(
            ExcludedMailbox.account == owner).distinct()))
        pending_paths = set(await session.scalars(select(LiveMailMark.folder).where(
            LiveMailMark.account == owner).distinct()))
        await session.commit()
    folders = [folder for folder in folders if folder.path not in conflicts]
    listed_paths = {folder.path for folder in folders if folder.selectable}
    if selection is not None:
        # Reconcile physical folder names against the entire catalog, but
        # never EXAMINE or download an unselected folder in the archive worker.
        folders = selection.selected(folders)
    paths = {folder.path for folder in folders if folder.selectable}
    complete = errors = reused_count = 0
    failure = None
    coverage = {}
    accelerated = set()
    indexed_coverage = {}
    late_imports = set()
    next_uids = {}
    reported = {}
    retried = set()
    queue = [folder for folder in folders if folder.selectable]
    while queue:
        folder = queue.pop(0)
        path = folder.path
        await scan.begin(path)
        if path in retried and cache is not None:
            cache.forget(folder)
            accelerated.discard(path)
        try:
            validity, total = await client.examine_folder(folder)
            total, headers, links, excluded, reused, stale_epoch, rounds = await scan_headers(
                client, folder, validity, total, previous, session, owner, excluded_paths, scan,
            )
            scan.check(path)
            next_uids[folder.path] = getattr(client, "last_examine_uidnext", None)
            saved = 0
            outside = outside_period(since, headers, links, excluded, validity)
            # The editor owns these transient versions. Archiving each autosave
            # would keep old drafts indefinitely after replacement or discard.
            mirrored = set()
            if getattr(folder, "kind", None) == "drafts" and any((h.message_id or "").startswith("<draft-") for h in headers.values()):
                from src.mail.draft_worker import mirrored_uids
                mirrored = await asyncio.to_thread(mirrored_uids, storage_path, folder.path, validity, headers)
                mirrored.difference_update(links)
                mirrored.difference_update(uid for epoch, uid in excluded if epoch == validity)
            # Stream one new original at a time. Never hold a transaction or
            # the writer slot across IMAP. Finish all flag changes together.
            imported = set()
            for uid in sorted(headers.keys() - links.keys() - mirrored - outside, reverse=True):
                if (validity, uid) in excluded:
                    continue
                scan.check(path)
                header = headers[uid]
                originals = dict(await client.fetch_folder_messages_full({uid}))
                if getattr(client, "archive_selection_changed", False):
                    raise ConnectionError("Archive selection changed during message fetch")
                if uid not in originals:
                    continue  # May have moved between FETCH commands. Retry next pass.
                raw = originals[uid]
                own_id = header.message_id or ""
                # No DB connection or writer lock while MIME is decoded. Nothing
                # is persisted until the scan and purge exclusion are rechecked.
                digest, prepared = await run_mail_work(_prepare_import, storage_path, raw)
                async with scan.writing(path):
                    if getattr(client, "archive_selection_changed", False):
                        raise ConnectionError("Archive selection changed during message parsing")
                    workspace_archive.pending_coverage.add(path)
                    # A MOVE, COPY or mailbox reset can give the same MIME a new UID.
                    # Resolve the exclusion before creating any files or archive rows.
                    if await is_excluded(session, digest, own_id):
                        del prepared
                        session.add(ExcludedMailbox(account=owner, folder=folder.path, uid_validity=validity,
                                                    uid=uid, is_read=not header.unread))
                        await session.commit()
                        changed = True
                        saved += 1
                        continue
                    original_path, digest = await asyncio.to_thread(_save_original, storage_path, raw, digest)
                    email = None
                    usable_id = bool(own_id and len(own_id) <= 255 and "\x00" not in own_id)
                    if usable_id:
                        email = await session.scalar(select(Email).where(Email.message_id == own_id))
                    new_key = own_id if usable_id and email is None else "sha256:" + digest
                    if email and email.raw_archive_path and email.raw_archive_path != original_path:
                        email = None  # Reused Message-ID must not overwrite a different original.
                    if email is None:
                        key = "sha256:" + digest
                        email = await session.scalar(select(Email).where(Email.message_id == key))
                    if email is not None and not email.raw_archive_path:
                        # The monitor may have reserved this ID before the
                        # planner scanned newer IDs. Revisit it after import.
                        late_imports.add(email.id)
                    if email is None:
                        email = Email(message_id=new_key,
                            sender=header.sender.replace("\x00", "")[:255], subject=header.subject.replace("\x00", "")[:500],
                            received_at=header.received_at or datetime.now(UTC), is_read=not header.unread)
                        session.add(email)
                        # Attachment paths use the database-assigned ID.
                        await session.flush()
                    if not email.raw_archive_path:
                        if isinstance(prepared, Exception):
                            raise prepared
                        if prepared is None:
                            prepared = await run_mail_work(_decode_original, raw)
                        email.raw_archive_path = original_path
                        email.imap_identifiers = [identifier for identifier in header.identifiers if "\x00" not in identifier]
                        email.body_text, email.body_html, email.recipients, parts = prepared
                        email.received_at = header.received_at or email.received_at or datetime.now(UTC)
                        email.attachments_metadata = await asyncio.to_thread(
                            _write_parts, parts, storage_path, email.id,
                        )
                        del parts
                    del prepared
                    await session.flush()
                    if len(reported) < MAX_LOCATIONS:
                        reported[email.id] = (header.message_id, header.sent_at)
                    pending = await session.get(LiveMailMark, (owner, folder.path, validity, uid))
                    if pending:
                        if pending.is_important:
                            email.is_important = True
                        if pending.is_favorite:
                            email.is_favorite = True
                        await promote_flag(session, email.id, pending)
                        await session.delete(pending)
                    await remember_folder(session, email.id, folder.path, not header.unread)
                    imported.add(uid)
                    links[uid] = EmailMailbox(email_id=email.id, folder=folder.path, uid=uid, uid_validity=validity,
                                              is_read=not header.unread, last_seen_at=datetime.now(UTC))
                    session.add(links[uid])
                    if getattr(client, "archive_selection_changed", False):
                        raise ConnectionError("Archive selection changed before commit")
                    await session.commit()
                    saved += 1
                    changed = True
                    mail_events.changed()
            async with scan.writing(path):
                flag_changes = []
                for offset, (uid, header) in enumerate(sorted(headers.items(), reverse=True)):
                    if offset and offset % 256 == 0:
                        await asyncio.sleep(0)
                    if uid in imported:
                        continue
                    if uid in mirrored or uid in outside:
                        saved += 1
                        continue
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
                            flag_changes.append((link, not header.unread))
                            if len(flag_changes) == 256:
                                await _flush_flags(session, path, flag_changes)
                                flag_changes.clear()
                            changed = True
                        saved += 1
                        continue
                if flag_changes:
                    await _flush_flags(session, path, flag_changes)
                # Sequence numbers can shift during enumeration. Remove stale links only
                # after a complete header scan. Keep archived originals on disk.
                if saved == total and len(headers) == total and not getattr(client, "archive_selection_changed", False):
                    # Only a complete, successful scan may retire a vanished live locator.
                    for (epoch, uid), skipped in excluded.items():
                        if epoch != validity or uid not in headers:
                            workspace_archive.pending_coverage.add(path)
                            await session.delete(skipped)
                            changed = True
                    if path in pending_paths or path in retried:
                        pending = await session.scalars(select(LiveMailMark).where(
                            LiveMailMark.account == owner, LiveMailMark.folder == path))
                        for mark in pending:
                            if mark.epoch != validity or mark.uid not in headers:
                                await session.delete(mark)
                    stale = [link.id for uid, link in links.items() if uid not in headers]
                    if stale:
                        workspace_archive.pending_coverage.add(path)
                        changed = True
                        for start in range(0, len(stale), 500):
                            await session.execute(delete(EmailMailbox).where(EmailMailbox.id.in_(stale[start:start + 500])))
                    if stale_epoch:
                        previous_epochs = await session.execute(delete(EmailMailbox).where(
                            EmailMailbox.folder == folder.path, EmailMailbox.uid_validity != validity))
                        if previous_epochs.rowcount > 0:
                            workspace_archive.pending_coverage.add(path)
                            changed = True
                if getattr(client, "archive_selection_changed", False):
                    raise ConnectionError("Archive selection changed during import")
                await session.commit()
            if saved == total and len(headers) == total:
                reused_count += reused
                if cache is not None and getattr(client, "archive_selection_intact", True):
                    marker = getattr(client, "archive_checkpoint", None) if mode else None
                    cache.remember(folder, validity, headers, links, marker, rounds, outside=outside)
                    if rounds:
                        accelerated.add(path)
                complete += 1
                coverage[folder.path] = FolderCoverage.from_headers(validity, headers)
                if mirrored or outside:
                    # Reconcile moves against the full IMAP scan. The index covers only
                    # persisted UIDs, so replacing an editor copy must not rebuild it.
                    indexed = FolderCoverage.from_unread_flags(
                        validity, ((uid, h.unread) for uid, h in headers.items()
                                   if uid not in mirrored and uid not in outside),
                    )
                    indexed_coverage[path] = replace(
                        indexed, outside_unread=sum(headers[uid].unread for uid in outside - mirrored),
                    )
            logger.info("Archived folder %s: %d/%d messages", folder.path, saved, total)
        except ScanConflict:
            await session.rollback()
            if scan.catalog_changed or path in retried:
                raise
            retried.add(path)
            session.expire_all()
            queue.insert(0, folder)
            continue
        except Exception as exc:
            await session.rollback()
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                # The reserve can also be crossed between preflight and a MIME write.
                raise
            if isinstance(exc, (ConnectionError, TimeoutError)):
                failure = "imap_unavailable"
            errors += 1
            logger.warning("Archive folder synchronization failed (%s)", type(exc).__name__)
        if not queue and scan.dirty:
            # An action may also target a folder visited earlier in this pass.
            if retried.intersection(scan.dirty):
                raise ScanConflict
            retried.update(scan.dirty)
            session.expire_all()
            queue.extend(f for f in folders if f.path in scan.dirty)
            for stale_path in scan.dirty:
                if coverage.pop(stale_path, None) is not None:
                    complete -= 1
                indexed_coverage.pop(stale_path, None)
        if archive_status["last_scan_at"] is None:
            archive_status.update(folders_archived=complete, folders_total=len(paths), errors=errors)
    async with scan.writing():
        if not errors and complete == len(paths):
            if excluded_paths - listed_paths:
                removed = await session.execute(delete(ExcludedMailbox).where(
                    ExcludedMailbox.account == owner, ExcludedMailbox.folder.not_in(listed_paths)))
                changed |= removed.rowcount > 0
            # Stop trusting IMAP locators for unobserved folders. Durable
            # ArchivedFolderMembership rows and saved originals remain intact.
            removed_folders = await session.execute(delete(EmailMailbox).where(EmailMailbox.folder.not_in(paths)))
            changed |= removed_folders.rowcount > 0
        await session.commit()

    async def verify_earlier(ambiguous, filing_paths):
        # Only earlier observations can miss the other half of an atomic MOVE.
        # Deduplicate checks when several originals moved during the same pass.
        # A rechecked folder now comes last in coverage, even when it
        # appeared first in LIST. Keep UI order separate from scan order.
        by_path = {folder.path: folder for folder in folders}
        order = list(coverage)
        last = max(i for i, path in enumerate(order) if path in ambiguous)
        for path in order[:last]:
            folder = by_path[path]
            if folder.path not in filing_paths:
                continue
            seen = coverage[folder.path]
            validity, total = await client.examine_folder(folder)
            if validity != seen.validity or total != seen.total or getattr(client, "archive_selection_changed", False):
                return False
            next_uid = getattr(client, "last_examine_uidnext", None)
            if next_uid is not None and next_uids[folder.path] is not None:
                if next_uid != next_uids[folder.path]:
                    return False
            else:
                headers = {h.uid: h for h in await client.all_folder_headers(total)}
                if getattr(client, "archive_selection_changed", False) or FolderCoverage.from_headers(validity, headers) != seen:
                    return False
        return True

    # Run even on idle scans so a backlog larger than one batch and
    # temporary failures recover without requiring an open browser.
    try:
        from src.mail.wait_reply import reconcile_waits

        await reconcile_waits(session, late_imports=late_imports, storage_path=storage_path)
        await session.commit()
    except Exception as exc:
        await session.rollback()
        logger.warning("Reply wait reconciliation deferred (%s)", type(exc).__name__)

    retry = False
    if not errors and complete == len(paths):
        generation = workspace_archive.generation
        moved = await reconcile_folder_moves(session, folders, coverage, scan=scan, verify_earlier=verify_earlier,
                                            filing_enabled=move_enabled and settings.imap_move_enabled and not conflicts)
        retry = moved is None
        if retry:
            complete -= 1
        else:
            changed |= moved
            coverage.update(indexed_coverage)
            changed |= await workspace_archive.publish(session, identity, generation, folders, move_enabled, coverage,
                                                       reported, membership_changed=moved)
    if cache is not None and not retry:
        scan.check()
        client._archive_headers = cache
        if mode and not errors and complete == len(paths):
            if (previous is None or previous.checkpoints != cache.checkpoints
                    or any(previous.folders.get(k) != cache.folders[k] for k in cache.checkpoints)):
                try:
                    await run_mail_work(save_checkpoints, cache)
                except ConnectionError:
                    logger.info("Skipping optional archive checkpoint write")
                scan.check()
            logger.info("IMAP incremental scan: %s, %d folders accelerated, %d checkpointed",
                        mode, len(accelerated), len(cache.checkpoints))
    state = "error" if errors else "starting" if complete != len(paths) else "folder_conflict" if conflicts else "ready"
    archive_status.update(state=state, folders_archived=complete, folders_total=len(paths) + len(conflicts), errors=errors)
    if state == "ready":
        archive_status["last_scan_at"] = datetime.now(UTC)
    if changed or any(archive_status[k] != value for k, value in before_status.items()):
        mail_events.changed()
    logger.info("IMAP archive scan finished for %d selectable folders, %d headers skipped", len(paths), reused_count)
    return retry, failure


def _scan_options(storage_path):
    preferences = read_sync(storage_path)
    root = Path(storage_path).resolve()
    while not root.exists() and root != root.parent:
        root = root.parent
    return preferences, shutil.disk_usage(root).free > preferences.reserve_gb * 1024**3


async def archive_worker(client, storage_path, wakeup=None, *, filing_ready=None, settings_changed=None, checks=None):
    wakeup = wakeup if wakeup is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    retry_extensions_at = 0.0
    deadline = 0.0
    while True:
        attempting_changes = False
        manual = checks is not None and checks.begin()
        wakeup.clear()
        if settings_changed is not None:
            if settings_changed.is_set():
                deadline = 0.0
            settings_changed.clear()
        interval = _SCAN_INTERVAL
        reason = "settings_unavailable"
        skipped = False
        try:
            preferences, enough_space = await to_thread(_scan_options, storage_path)
            if "interval_seconds" in preferences.model_fields_set:
                interval = preferences.interval_seconds
            # A manual pass before the regular deadline should not postpone it.
            if not manual or deadline <= loop.time():
                deadline = loop.time() + interval
            if not enough_space:
                skipped = True
                raise OSError(errno.ENOSPC, "Insufficient free disk space for mail archive")
            reason = "imap_unavailable"
            await client.connect(select_mailbox=False)
            if (preferences.incremental_imap and loop.time() >= retry_extensions_at
                    and hasattr(client, "enable_archive_changes")):
                attempting_changes = True
                try:
                    await client.enable_archive_changes()
                except Exception as exc:
                    # An interrupted ENABLE leaves the connection state unknown.
                    logger.info("Retrying without archive extensions (%s)", type(exc).__name__)
                    retry_extensions_at = loop.time() + 600
                    attempting_changes = False
                    await client.disconnect()
                    await client.connect(select_mailbox=False)
            reason = "archive_error"
            async with AsyncSessionLocal() as session:
                result = await sync_imap_archive(client, session, storage_path)
                if filing_ready is not None and archive_folder_lock.filing_ready:
                    filing_ready.set()
            reason = result or {"ready": None, "folder_conflict": "folder_conflict",
                                "starting": "incomplete"}.get(archive_status["state"], "archive_error")
        except Exception as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                reason = "low_space"
            elif isinstance(exc, (ConnectionError, TimeoutError)):
                reason = "imap_unavailable"
            changed = archive_status["state"] != "error" or archive_status["errors"] != 1
            archive_status.update(state="error", errors=1)
            if changed:
                mail_events.changed()
            logger.warning("Archive synchronization failed (%s)", type(exc).__name__)
        finally:
            await client.disconnect()
        if checks is not None:
            checks.finish("skipped" if skipped else "error" if reason else "completed", reason)
        if archive_status["state"] == "error":
            if attempting_changes:
                retry_extensions_at = loop.time() + 600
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
        if manual and deadline <= loop.time():
            # If it ran across the deadline, this pass already covered that tick.
            deadline += interval
        remaining = deadline - loop.time()
        if remaining > 0:
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=remaining)
            except TimeoutError:
                pass
