"""Move archived memberships and their exact live copies, when present."""

import asyncio
import hashlib
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace, workspace_move
from src.db import get_db
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox, PhysicalArchiveFolder
from src.db.models import Email
from src.mail.archive_workspace import workspace_archive
from src.mail.archive_attachments import ArchiveUnavailable, is_original_sha256, stored_original
from src.mail.archive_original import _open_original
from src.config import settings
from src.mail.events import mail_events
from src.mail.folders import MailboxFolder, is_move_target, move_source_state
from src.mail.imap_move import IMAPMoveError, listed_mailbox, listed_target, valid_uid
from src.mail.message_marks import account_key
from src.mail.thread_move import preflight_thread_move, preview_message_move

router = APIRouter(route_class=workspace.MoveRoute)
FolderPath = Annotated[str, Field(min_length=1, max_length=1024)]


class ArchiveMove(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_folder: FolderPath
    destination_folder: FolderPath
    include_sent: bool = False


def conflict(code):
    return HTTPException(409, detail={"code": code})


async def move_live_copy(link, digest, request, destination_epoch, *, automatic=False):
    observed = {}
    try:
        return await _verified_move(link, digest, request, destination_epoch, observed, automatic)
    except Exception as exc:
        if observed:
            # A disconnection during session teardown cannot turn a write into a safe retry.
            raise conflict("outcome_unknown") from exc
        raise


async def _verified_move(link, digest, request, destination_epoch, confirmed, automatic):
    # Share admission, the durable uncertain-outcome journal, and UID MOVE
    # preconditions with live-reader moves. The browser confirms one folder
    # change; archive identities are resolved only on this side of the API.
    with workspace_move.operation_slot() as (journal, generation):
        workspace_move.store.reserve_preview(generation)
        async with workspace.imap_session(timeout_seconds=None) as client:
            data = await preview_message_move(
                client, anchor_folder=link.folder, anchor_uidvalidity=link.uid_validity,
                anchor_uid=link.uid, destination_folder=request.destination_folder,
            )
            if data["destination_uidvalidity"] != destination_epoch:
                raise conflict("stale_destination")
            # Preview leaves the source examined with its epoch checked. Verify
            # the full original, including reused Message-IDs, before a write.
            raw = await client.fetch_folder_messages_full({link.uid})
            if len(raw) != 1 or raw[0][0] != link.uid or hashlib.sha256(raw[0][1]).hexdigest() != digest:
                raise conflict("stale_source")
            state = data["rows"][0]["state"]
            if state != "eligible" and not (state == "sent_opt_in" and request.include_sent):
                raise HTTPException(403, detail={"code": "protected_source"})
            account_key = workspace._move_account_key()
            journal_account = hashlib.sha256(workspace._move_account_identity()).hexdigest()
            if (link.uid_validity, link.uid) in workspace_move.unresolved_pairs(journal, journal_account):
                raise conflict("reconciliation_required")
            preview = workspace_move.store.issue(data, account_key, journal_account, request.destination_folder,
                                                 journal, generation)
            row = preview["rows"][0]["row_id"]
            confirmation = workspace_move.ConfirmRequest(
                preview_id=preview["preview_id"], selected_row_ids=[row], include_sent=request.include_sent,
            )
            plan = workspace_move.store.consume(confirmation, account_key, journal, generation)
            failures = {}
            deadline = asyncio.get_running_loop().time() + workspace_move.CONFIRM_SECONDS
            outcome = await workspace_move.execute_selection(
                client, plan, [row], journal, deadline, confirmed_locations=confirmed, failure_codes=failures,
            )
            status = outcome["results"][0]["status"]
            if status != "moved":
                if status == "unknown":
                    confirmed[row] = None
                    raise conflict("outcome_unknown")
                if not automatic:
                    raise conflict("move_not_completed")
                if status == "not_attempted":
                    raise conflict("move_busy")
                reason = failures.get(row)
                raise conflict("imap_unavailable" if reason == "imap_unavailable" else "move_refused")
            return confirmed[row]


@router.post("/archive/{email_id}/move")
async def move_archive_message(email_id: Annotated[int, Field(gt=0, le=2_147_483_647)],
                               change: ArchiveMove, request: Request, db: AsyncSession = Depends(get_db)):
    wakeup = getattr(request.app.state, "archive_wakeup", None)
    async with workspace_move.archive_move_slot():
        workspace_move.archive_folder_lock.affect(change.source_folder, change.destination_folder)
        result = await move_membership(
            db, email_id, change, allow_archive_only=getattr(request.state, "panel_cookie_authenticated", False),
            wakeup=wakeup,
        )
        folders = (change.source_folder, change.destination_folder) if result["scope"] == "archive_and_imap" else ()
        try:
            await workspace_archive.refresh_visibility(db, moved_folders=folders)
        finally:
            mail_events.changed()
        return result


async def move_membership(db, email_id, change, *, allow_archive_only=False, wakeup=None,
                          expected_source=None, expected_destination_epoch=None, planned=None):
    """Move and commit under archive_folder_lock. Caller refreshes the archive view after the batch."""
    if change.source_folder == change.destination_folder:
        raise HTTPException(422, detail={"code": "same_folder"})
    target = await db.get(PhysicalArchiveFolder, change.destination_folder)
    local = target is not None
    source_local = await db.get(PhysicalArchiveFolder, change.source_folder)
    if (local and target.folder_conflict) or (source_local and source_local.folder_conflict):
        raise conflict("folder_name_conflict")
    snapshot = workspace_archive.verified_catalog(db) if expected_source is not None else workspace_archive.current(db)
    if local:
        if not allow_archive_only:
            raise HTTPException(403, detail={"code": "owner_session_required"})
    else:
        workspace._require_moves()
        if snapshot is None or workspace.archive_status["state"] not in ("ready", "folder_conflict"):
            raise conflict("sync_required")
        target = next((f for f in snapshot.folders if f.path == change.destination_folder), None)
        if target is None or target.path not in snapshot.coverage or not is_move_target(target):
            raise HTTPException(403, detail={"code": "protected_destination"})
    original = await db.scalar(select(Email.raw_archive_path).where(
        Email.id == email_id, Email.archive_trashed_at.is_(None),
    ).with_for_update())
    if not original:
        raise HTTPException(404, detail={"code": "archive_message_unavailable"})
    source = await db.get(ArchivedFolderMembership, (email_id, change.source_folder))
    if source is None:
        raise conflict("stale_source")
    links = (await db.scalars(select(EmailMailbox).where(
        EmailMailbox.email_id == email_id, EmailMailbox.folder == source.folder,
    ).limit(2))).all()
    if links and local:
        raise conflict("live_copy_requires_imap_folder")
    if len(links) > 1:
        raise conflict("ambiguous_source")
    if not links and source.last_live_epoch is not None:
        raise conflict("sync_required")
    if expected_source is not None:
        if len(links) != 1 or (links[0].uid_validity, links[0].uid) != expected_source:
            raise conflict("stale_source")
        if local or snapshot.coverage[target.path].validity != expected_destination_epoch:
            raise conflict("stale_destination")
    dest = await db.get(ArchivedFolderMembership, (email_id, target.path))
    if planned is not None:
        # A detached row must never turn into an IMAP operation (or vice
        # versa) after the owner approved the checklist.
        if (original != planned["path"] or source.last_live_epoch != planned["epoch"]
                or bool(links) != (planned["scope"] == "archive_and_imap")
                or links and (links[0].uid_validity, links[0].uid) != (planned["uid_validity"], planned["uid"])):
            raise conflict("stale_source")
        if (local != (expected_destination_epoch == 0) or not local and
                snapshot.coverage[target.path].validity != expected_destination_epoch):
            raise conflict("stale_destination")
        if dest is not None or await db.scalar(select(EmailMailbox.id).where(
            EmailMailbox.email_id == email_id, EmailMailbox.folder == target.path,
        ).limit(1)) is not None:
            raise conflict("stale_destination")
    if dest is None:
        dest = ArchivedFolderMembership(email_id=email_id, folder=target.path, is_read=source.is_read)
        db.add(dest)
    if links:
        link = links[0]
        marker = snapshot.coverage.get(source.folder)
        if marker is None or marker.validity != link.uid_validity:
            raise conflict("sync_required")
        try:
            async with asyncio.timeout(workspace_move.CONFIRM_SECONDS + 15):
                location = await move_live_copy(
                    link, Path(original).stem, change, snapshot.coverage[target.path].validity,
                    automatic=expected_source is not None,
                )
        except IMAPMoveError as exc:
            raise workspace._move_error(exc) from exc
        except TimeoutError as exc:
            raise conflict("outcome_unknown") from exc
        finally:
            # Even a lost response can mean the server filed the message.
            # The worker waits on the same lock until our transaction ends.
            if wakeup is not None:
                wakeup.set()
        link.folder = target.path
        link.uid_validity = dest.last_live_epoch = location.destination_uidvalidity
        link.uid = location.destination_uid
        link.last_seen_at = datetime.now(UTC)
    await db.delete(source)
    try:
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        if links:
            workspace_archive.invalidate()
            raise conflict("outcome_unknown") from exc
        raise
    return {"status": "moved", "scope": "archive_and_imap" if links else "archive"}


class ArchiveAnchor(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    email_id: int = Field(gt=0, le=2_147_483_647)
    folder: FolderPath
    archive_revision: str | None = Field(default=None, min_length=1, max_length=128)


class ArchivePreview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    anchor: ArchiveAnchor
    scope: Literal["thread", "message"] = "thread"
    destination_folder: FolderPath


# Separate namespace from live-reader plans. The same admission lock, journal
# and generation guard both stores. UIDVALIDITY zero is never a live identity:
# it pairs an archive-only row with its email ID for the store's deduplication.
archive_store = workspace_move.PreviewStore()


def _owner(request):
    if not getattr(request.state, "panel_cookie_authenticated", False):
        raise HTTPException(403, detail={"code": "owner_session_required"})
    return hashlib.sha256((settings.app_auth_username + ":" + workspace._move_account_key()
                           + ":" + str(settings.mail_storage_path)).encode()).hexdigest()


async def _checklist(db, anchor, destination, *, single=False):
    snapshot = workspace_archive.current(db)
    if snapshot is None or workspace.archive_status["state"] not in ("ready", "folder_conflict"):
        raise conflict("sync_required")
    index = snapshot.index
    if anchor.email_id not in index.by_folder.get(anchor.folder, {}):
        raise conflict("stale_source")
    if anchor.folder == destination:
        raise HTTPException(422, detail={"code": "same_folder"})
    try:
        folder = listed_mailbox(index.folders, anchor.folder)
        local = await db.get(PhysicalArchiveFolder, destination)
        if local:
            target = MailboxFolder(local.path, local.delimiter, True)
            if local.folder_conflict or destination in snapshot.coverage:
                raise conflict("folder_name_conflict")
            if not is_move_target(target):
                raise HTTPException(403, detail={"code": "protected_destination"})
            target_epoch = 0
        else:
            workspace._require_moves()
            target = listed_target(snapshot.folders, destination)
            if not snapshot.move_enabled or target.path not in snapshot.coverage:
                raise conflict("sync_required")
            target_epoch = snapshot.coverage[target.path].validity
    except IMAPMoveError as exc:
        raise workspace._move_error(exc) from exc
    ids, partial, version, name, grouping_revision = await workspace.indexed_branch(db, index, folder, anchor.email_id)
    if anchor.archive_revision and version != anchor.archive_revision:
        raise conflict("stale_source")
    if single:
        ids = [anchor.email_id]
        partial = False
    if len(ids) > workspace_move.MAX_PREVIEW_ROWS:
        raise conflict("preview_too_large")
    # Initial preview checks the reader revision. Confirmation checks the
    # grouping, originals and locations again, independently of badge changes.
    context = (folder.by_cargo, grouping_revision, name, partial, tuple(ids))
    members = index.members(anchor.folder, ids)
    members.sort(key=lambda m: (m.id == anchor.email_id, m.received_at, m.id), reverse=True)
    originals = dict((await db.execute(select(Email.id, Email.raw_archive_path).where(
        Email.id.in_(ids), Email.archive_trashed_at.is_(None),
    ))).all())
    retained = {(m.email_id, m.folder): m.last_live_epoch for m in await db.scalars(
        select(ArchivedFolderMembership).where(ArchivedFolderMembership.email_id.in_(ids)))}
    live = defaultdict(list)
    for link in await db.scalars(select(EmailMailbox).where(EmailMailbox.email_id.in_(ids))):
        live[link.email_id, link.folder].append((link.uid_validity, link.uid))
    folders = {f.path: f for f in index.folders}
    conflicts = set(await db.scalars(select(PhysicalArchiveFolder.path).where(PhysicalArchiveFolder.folder_conflict)))
    rows = []
    for member in members:
        key = member.id, member.folder
        path = originals.get(member.id)
        if member.id not in originals or path != member.raw_archive_path:
            raise conflict("stale_source")
        role = move_source_state(folders[member.folder]) if member.folder in folders else "protected"
        links = live.get(key, [])
        if (member.id, destination) in retained or (member.id, destination) in live:
            role = "already_at_destination"
        elif (key not in retained or member.folder in conflicts or not path or
              not is_original_sha256(Path(path).stem) or len(links) > 1):
            role = "protected"
        elif links:
            marker = snapshot.coverage.get(member.folder)
            if (local or marker is None or marker.validity != retained[key]
                    or not valid_uid(member.uid) or not valid_uid(member.uid_validity)
                    or links[0] != (member.uid_validity, member.uid) or member.uid_validity != marker.validity):
                role = "protected"
        elif retained[key] is not None or member.uid is not None:
            role = "protected"
        header = index.title_headers[member.id]
        rows.append({
            "email_id": member.id, "folder": member.folder or "Без папки", "path": path, "epoch": retained.get(key),
            "uid_validity": member.uid_validity or 0, "uid": member.uid or member.id,
            "scope": "archive_and_imap" if links else "archive", "is_anchor": member.id == anchor.email_id, "single": single,
            "context": context, "message_id": header.message_id, "identifiers": header.identifiers,
            "sent_at": index.sent_dates.get(member.id),
            "locations": tuple((r.folder, r.uid_validity, r.uid) for r in index.locations[member.id]),
            "sender": member.sender, "subject": member.subject or "(Без темы)",
            "date": member.received_at.isoformat(), "state": role,
        })
    return {"rows": rows, "complete": not partial, "destination_uidvalidity": target_epoch}


@router.post("/archive/move/preview")
async def preview_archive_move(change: ArchivePreview, request: Request, db: AsyncSession = Depends(get_db)):
    account = _owner(request)
    async with workspace_move.archive_move_slot():
        data = await _checklist(db, change.anchor, change.destination_folder, single=change.scope == "message")
        with workspace_move.operation_slot() as (journal, generation):
            archive_store.reserve_preview(generation)
            journal_account = hashlib.sha256(workspace._move_account_identity()).hexdigest()
            result = archive_store.issue(data, account, journal_account, change.destination_folder, journal, generation)
    for row, private in zip(result["rows"], data["rows"], strict=True):
        row.update(is_anchor=private["is_anchor"], scope=private["scope"])
    return result


async def _preflight(db, plan, rows):
    def available():
        try:
            for row in rows:
                path = stored_original(settings.mail_storage_path, row["path"])
                if path is None:
                    return False
                with _open_original(path) as (original, _):
                    if hashlib.file_digest(original, "sha256").hexdigest() != path.stem:
                        return False
        except (ArchiveUnavailable, OSError):
            return False
        return True

    if not await asyncio.to_thread(available):
        raise conflict("stale_source")
    linked = [row for row in rows if row["scope"] == "archive_and_imap"]
    if not linked:
        return
    expected = set(await db.scalars(select(EmailMailbox.uid).where(
        EmailMailbox.folder == plan.destination_folder, EmailMailbox.uid_validity == plan.destination_uidvalidity,
    )))
    # A purged archive original can still occupy a known UID on IMAP.
    # Match the scanner's coverage without exposing it as a selectable row.
    expected.update(await db.scalars(select(ExcludedMailbox.uid).where(
        ExcludedMailbox.account == account_key(), ExcludedMailbox.folder == plan.destination_folder,
        ExcludedMailbox.uid_validity == plan.destination_uidvalidity,
    )))
    try:
        async with workspace.imap_session() as client:
            await preflight_thread_move(client, rows=linked, destination_folder=plan.destination_folder,
                                        destination_uidvalidity=plan.destination_uidvalidity)
            snapshot = workspace_archive.current(db)
            if not snapshot:
                raise conflict("sync_required")
            target = listed_target(snapshot.folders, plan.destination_folder)
            epoch, total = await client.examine_move_folder(target, error="stale_destination")
            if (epoch != plan.destination_uidvalidity or total != len(expected)
                    or total and await client.search_move_uids(limit=total) != expected):
                raise conflict("stale_destination")
    except IMAPMoveError as exc:
        raise workspace._move_error(exc) from exc


@router.post("/archive/move/confirm")
async def confirm_archive_move(change: workspace_move.ConfirmRequest, request: Request, db: AsyncSession = Depends(get_db)):
    account = _owner(request)
    async with workspace_move.archive_move_slot():
        with workspace_move.operation_slot() as (journal, generation):
            plan = archive_store.consume(change, account, journal, generation)
            blocked = workspace_move.unresolved_pairs(journal, plan.journal_account)
        first = next(row for row in plan.rows.values() if row["is_anchor"])
        anchor = ArchiveAnchor(email_id=first["email_id"], folder=first["folder"])
        current = await _checklist(db, anchor, plan.destination_folder, single=first["single"])
        if current["destination_uidvalidity"] != plan.destination_uidvalidity:
            raise conflict("stale_destination")
        for row in current["rows"]:
            if (row["uid_validity"], row["uid"]) in blocked:
                row["state"] = "protected"
        if current["rows"] != list(plan.rows.values()):
            raise conflict("stale_source")
        selected = [plan.rows[key] for key in change.selected_row_ids]
        deadline = asyncio.get_running_loop().time() + workspace_move.CONFIRM_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                await _preflight(db, plan, selected)
        except TimeoutError as exc:
            raise HTTPException(503, detail={"code": "preflight_timeout"}) from exc
        except HTTPException as exc:
            # Only preflight is guaranteed not to have attempted any MOVE.
            if exc.status_code == 503 and isinstance(exc.detail, str):
                raise HTTPException(503, detail={"code": "imap_unavailable"}) from exc
            raise
        results = [{"row_id": key, "status": "not_attempted", "scope": plan.rows[key]["scope"]}
                   for key in change.selected_row_ids]
        wakeup = getattr(request.app.state, "archive_wakeup", None)
        moved = set()
        try:
            for result, row in zip(results, selected, strict=True):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                transfer = ArchiveMove(source_folder=row["folder"], destination_folder=plan.destination_folder,
                                       include_sent=row["state"] == "sent_opt_in" and change.include_sent)
                try:
                    async with asyncio.timeout_at(deadline):
                        await move_membership(db, row["email_id"], transfer, allow_archive_only=True, planned=row,
                                              expected_destination_epoch=plan.destination_uidvalidity, wakeup=wakeup)
                except (HTTPException, SQLAlchemyError, OSError) as exc:
                    await db.rollback()
                    code = (exc.detail.get("code") if isinstance(exc, HTTPException)
                            and isinstance(exc.detail, dict) else "outcome_unknown")
                    result.update(status="unknown" if code == "outcome_unknown" else "not_moved", code=code)
                    break
                result["status"] = "moved"
                if row["scope"] == "archive_and_imap":
                    moved.update((row["folder"], plan.destination_folder))
        finally:
            if any(row["status"] in ("moved", "unknown") for row in results):
                try:
                    await workspace_archive.refresh_visibility(db, moved_folders=moved)
                finally:
                    mail_events.changed()
        return {"results": results}
