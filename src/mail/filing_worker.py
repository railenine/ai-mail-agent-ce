"""Apply owner-approved physical filing rules to verified archive/IMAP identities."""
import asyncio
import logging

from fastapi import HTTPException
from sqlalchemy import case, select

from src.api.archive_move import ArchiveMove, move_membership
from src.config import settings
from src.db import AsyncSessionLocal
from src.db.archive_models import EmailMailbox, ImapFilingConfig, ImapFilingCursor, ImapFilingReceipt
from src.mail.archive import archive_folder_lock, archive_status
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.filing_filters import first_filing_match
from src.mail.folders import move_source_state
from src.mail.message_marks import account_key

logger = logging.getLogger(__name__)
BATCH_SIZE = 32
MOVE_LIMIT = 4
_SKIP = {
    "ambiguous_source", "stale_source", "protected_source", "protected_destination",
    "destination_epoch_changed", "folder_unavailable", "folder_name_conflict",
    "reconciliation_required", "outcome_unknown", "archive_message_unavailable", "move_refused",
}
_TRANSIENT = {"imap_unavailable", "move_busy", "move_store_unavailable", "preview_capacity", "sync_required",
              "move_disabled", "move_unsupported"}


async def next_source(db, config, snapshot):
    cursors = {c.source_folder:c for c in await db.scalars(select(ImapFilingCursor).where(
        ImapFilingCursor.account == config.account))}
    allowed = set()
    for folder in snapshot.folders:
        marker = snapshot.coverage.get(folder.path)
        if marker is None or move_source_state(folder) != "eligible":
            continue
        allowed.add(folder.path)
        cursor = cursors.get(folder.path)
        if cursor is None:
            cursor = ImapFilingCursor(account=config.account, source_folder=folder.path)
            db.add(cursor)
        if cursor.revision != config.revision or cursor.uid_validity != marker.validity:
            # Only a complete scan of the new UID namespace can establish its live locators.
            cursor.revision = config.revision
            cursor.uid_validity = marker.validity
            cursor.last_uid = 0
    await db.flush()
    cursor = ImapFilingCursor
    pending = select(EmailMailbox.id).where(EmailMailbox.folder == cursor.source_folder,
        EmailMailbox.uid_validity == cursor.uid_validity, EmailMailbox.uid > cursor.last_uid).exists()
    query = select(cursor).where(cursor.account == config.account, cursor.revision == config.revision, pending)
    query = query.order_by(case((cursor.source_folder > (config.next_after_folder or ""), 0), else_=1),
                           cursor.source_folder)
    return next((row for row in await db.scalars(query) if row.source_folder in allowed), None)


def record_problem(config, code, source, uid):
    changed = (config.last_error, config.last_error_folder) != (code, source)
    config.last_error, config.last_error_folder, config.last_error_uid = code, source, uid
    return changed


async def destination_for(db, email_id, source, config, snapshot, filing_sources):
    rule, incomplete = await first_filing_match(db, email_id, config.rules)
    if incomplete:
        return None, "incomplete_text"
    if rule is None or rule["destination"] == source:
        return None, None
    destination = rule["destination"]
    marker = snapshot.coverage.get(destination)
    if marker is None:
        return None, "destination_unavailable"
    if config.destination_epochs.get(destination) != marker.validity:
        return None, "destination_epoch_changed"
    locations = list(await db.scalars(select(EmailMailbox.folder).where(EmailMailbox.email_id == email_id)))
    if destination in locations:
        return None, "destination_copy_exists"
    if sum(folder in filing_sources for folder in locations) > 1:
        return None, "ambiguous_source"
    return destination, None


async def reserve_original(db, receipt, config, email_id, source, uid):
    """Make a claim survive process death before contacting the remote mail server."""
    if receipt is None:
        receipt = ImapFilingReceipt(account=config.account, email_id=email_id)
        db.add(receipt)
    receipt.revision = config.revision
    receipt.state, receipt.source_folder, receipt.source_uid = "reserved", source, uid
    await db.commit()
    return receipt


async def recover_reserved(db, config):
    reserved = await db.scalars(select(ImapFilingReceipt).where(
        ImapFilingReceipt.account == config.account, ImapFilingReceipt.state == "reserved").limit(BATCH_SIZE))
    recovered = False
    for receipt in reserved:
        receipt.state = "uncertain"
        record_problem(config, "outcome_unknown", receipt.source_folder, receipt.source_uid)
        recovered = True
    return recovered


async def run_filing_batch(db):
    """Return whether another short batch may run before the next archive scan."""
    if not (settings.imap_enabled and settings.imap_move_enabled and settings.mail_sync_on_start):
        return False
    async with archive_folder_lock:
        # New UIDs are imported newest first. A cursor must never skip the
        # lower UIDs that a partial scan has yet to commit.
        if not archive_folder_lock.filing_ready:
            archive_folder_lock.affect()
            return False
        # The owner and worker take the same folder lock. Also serialize revisions in PostgreSQL.
        account = account_key()
        config = await db.get(ImapFilingConfig, account, with_for_update=True, populate_existing=True)
        if not config or not any(rule["enabled"] for rule in config.rules):
            return False
        recovered = await recover_reserved(db, config)
        if recovered:
            await db.commit()
            mail_events.changed()
            config = await db.get(ImapFilingConfig, account, with_for_update=True, populate_existing=True)
            if not config or not any(rule["enabled"] for rule in config.rules):
                return False
        snapshot = workspace_archive.verified_catalog(db)
        if not snapshot or not snapshot.move_enabled or archive_status["state"] not in {"ready", "folder_conflict"}:
            return False
        cursor = await next_source(db, config, snapshot)
        if cursor is None:
            await db.commit()
            return False
        source, epoch, revision = cursor.source_folder, cursor.uid_validity, config.revision
        filing_sources = {f.path for f in snapshot.folders if f.path in snapshot.coverage and move_source_state(f) == "eligible"}
        candidates = (await db.execute(select(EmailMailbox.uid, EmailMailbox.email_id)
            .where(EmailMailbox.folder == source, EmailMailbox.uid_validity == epoch, EmailMailbox.uid > cursor.last_uid)
            .order_by(EmailMailbox.uid).limit(BATCH_SIZE))).all()
        config.next_after_folder = source
        moved = set()
        moves = 0
        notify = False
        retry_later = False
        deadline = asyncio.get_running_loop().time() + 3
        try:
            for position, (uid, email_id) in enumerate(candidates):
                if position and asyncio.get_running_loop().time() >= deadline:
                    break
                receipt = await db.get(ImapFilingReceipt, (account, email_id))
                if receipt and (receipt.revision == revision or receipt.state != "confirmed"):
                    cursor.last_uid = uid
                    continue
                destination, problem = await destination_for(db, email_id, source, config, snapshot, filing_sources)
                if problem:
                    notify |= record_problem(config, problem, source, uid)
                if destination is None:
                    cursor.last_uid = uid
                    continue

                await reserve_original(db, receipt, config, email_id, source, uid)
                # Committing the claim released our PostgreSQL row lock. Verify the approved
                # revision again and hold it while performing the network write.
                config = await db.get(ImapFilingConfig, account, with_for_update=True, populate_existing=True)
                cursor = await db.get(ImapFilingCursor, (account, source), populate_existing=True)
                receipt = await db.get(ImapFilingReceipt, (account, email_id), populate_existing=True)
                if (not receipt or receipt.revision != revision or receipt.state == "confirmed"
                        or (receipt.source_folder, receipt.source_uid) != (source, uid)):
                    break
                if not config or config.revision != revision or not cursor or cursor.uid_validity != epoch:
                    await db.delete(receipt)  # This executor has not attempted a write.
                    break
                # Commit confirmation and cursor only with the proven COPYUID and membership.
                receipt.state = "confirmed"
                cursor.last_uid = max(uid, cursor.last_uid)
                try:
                    await move_membership(db, email_id, ArchiveMove(source_folder=source, destination_folder=destination),
                                          expected_source=(epoch, uid),
                                          expected_destination_epoch=config.destination_epochs[destination])
                except HTTPException as error:
                    await db.rollback()
                    config = await db.get(ImapFilingConfig, account, with_for_update=True, populate_existing=True)
                    if not config:
                        break
                    code = error.detail.get("code", "imap_unavailable") if isinstance(error.detail, dict) else "imap_unavailable"
                    if code == "stale_destination":
                        code = "destination_epoch_changed"
                    if code in {"source_not_read_write", "move_not_completed"}:
                        code = "move_refused"
                    if code not in _SKIP and code not in _TRANSIENT:
                        code = "outcome_unknown"
                    receipt = await db.get(ImapFilingReceipt, (account, email_id), populate_existing=True)
                    if receipt and receipt.revision == revision:
                        if code in {"outcome_unknown", "reconciliation_required"}:
                            receipt.state = "uncertain"
                        else:
                            await db.delete(receipt)  # The command provably didn't take effect.
                    if config.revision != revision:
                        break
                    cursor = await db.get(ImapFilingCursor, (account, source))
                    config.next_after_folder = source
                    notify |= record_problem(config, code, source, uid)
                    if code in _TRANSIENT:
                        retry_later = True
                    elif cursor and cursor.revision == revision and cursor.uid_validity == epoch:
                        cursor.last_uid = max(uid, cursor.last_uid)
                    # A lost response is never retried. Let the independent scan reconcile it.
                    break
                moved.update((source,destination))
                moves += 1
                if moves >= MOVE_LIMIT or asyncio.get_running_loop().time() >= deadline:
                    break
                config = await db.get(ImapFilingConfig, account, with_for_update=True, populate_existing=True)
                if not config or config.revision != revision:
                    break
            await db.commit()
        finally:
            try:
                if moved:
                    await workspace_archive.refresh_visibility(db, moved_folders=moved)
            finally:
                if moved or notify:
                    mail_events.changed()
        return bool(candidates) and not retry_later


async def filing_worker(ready):
    """A completed scan wakes filing. Backlogs drain without repeatedly scanning IMAP."""
    while True:
        await ready.wait()
        ready.clear()
        try:
            async with AsyncSessionLocal() as db:
                more = await run_filing_batch(db)
        except Exception as exc:
            logger.warning("Automatic filing deferred (%s)", type(exc).__name__)
            more = False
        if more:
            # Release the session and folder lock between batches for interactive operations.
            await asyncio.sleep(.5)
            ready.set()
