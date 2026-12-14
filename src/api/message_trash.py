"""Reversible per-message deletion from independently selected storage locations."""

import asyncio
import hashlib
import secrets
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from src.api import workspace, workspace_move
from src.api.compose import Input, LiveSource, SourceId, owner_key
from src.api.workspace_reader import read_body_selector, read_flag_key
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db
from src.db.archive_models import MessageTrashItem
from src.mail.archive_attachments import is_original_sha256
from src.mail.archive import remember_folder
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.imap_move import IMAPMoveError, listed_mailbox, listed_trash, move_folder_listing


def require_owner(request: Request):
    if not getattr(request.state, "panel_cookie_authenticated", False):
        raise HTTPException(403, detail="Войдите в почтовую панель для удаления писем.")


router = APIRouter(prefix="/message-trash", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner)])
SELECTION_TTL = 30 * 60


class ArchiveSource(Input):
    archive_id: SourceId
    folder: workspace.MoveFolderPath | None = None


class Preview(Input):
    messages: list[ArchiveSource | LiveSource] = Field(min_length=1, max_length=100)


class Choice(Input):
    token: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32}$")]
    archive: bool
    imap: bool


class Apply(Input):
    scope: Literal["archive", "imap", "both"]
    items: list[Choice] = Field(min_length=1, max_length=100)


async def trash_catalog(snapshot, live_requested):
    if not (settings.imap_enabled and settings.imap_move_enabled):
        return None
    try:
        if snapshot:
            if not snapshot.move_enabled:
                return None
            target = listed_trash(snapshot.folders)
            marker = snapshot.coverage.get(target.path)
            return (snapshot.folders, target, marker.validity) if marker else None
        if live_requested:
            async with workspace.imap_session() as client:
                folders = move_folder_listing(await client.move_folder_listing())
                target = listed_trash(folders)
                epoch, _ = await client.examine_move_folder(target, error="stale_destination")
                return folders, target, epoch
    except (HTTPException, IMAPMoveError, TimeoutError):
        pass  # The independent archive option remains available.
    return None


def live_location(catalog, path, epoch, uid, *, wire=None, digest=None):
    if not catalog:
        return None
    folders, target, target_epoch = catalog
    try:
        source = listed_mailbox(folders, path)
    except IMAPMoveError:
        return None
    if source.kind == "trash" or source.path == target.path or (wire and wire != source.quoted_name()):
        return None
    return {"folder": path, "epoch": epoch, "uid": uid, "source_wire": source.quoted_name(),
            "trash": target.path, "trash_epoch": target_epoch, "trash_wire": target.quoted_name(), "digest": digest}


@router.post("/preview")
async def preview(request: Preview, db: AsyncSession = Depends(get_db)):
    snapshot = workspace_archive.current(db)
    ids = {m.archive_id for m in request.messages if isinstance(m, ArchiveSource)}
    cards = {}
    for m in request.messages:
        if isinstance(m, LiveSource):
            card = read_body_selector(m.read_binding, read_flag_key())
            if card is None:
                raise HTTPException(409, detail={"code": "stale_source"})
            cards[m.read_binding] = card
            indexed = snapshot.index.live_uids.get(card.folder.path, {}).get(card.uid) if snapshot else None
            if indexed and indexed.uid_validity == card.uid_validity:
                ids.add(indexed.id)
    emails = {row.id: row for row in (await db.execute(select(
        Email.id, Email.raw_archive_path, Email.archive_trashed_at,
    ).where(Email.id.in_(ids)))).all()}
    links = defaultdict(list)
    for link in await db.scalars(select(EmailMailbox).where(EmailMailbox.email_id.in_(ids))):
        marker = snapshot.coverage.get(link.folder) if snapshot else None
        if marker and marker.validity == link.uid_validity:
            links[link.email_id].append(link)
    catalog = await trash_catalog(snapshot, bool(cards))
    owner = owner_key()
    now = int(time.time())
    await db.execute(delete(MessageTrashItem).where(MessageTrashItem.expires < now))
    result = []
    seen_archive, seen_live = set(), set()
    for message in request.messages:
        if isinstance(message, LiveSource):
            card = cards[message.read_binding]
            location = live_location(catalog, card.folder.path, card.uid_validity, card.uid, wire=card.folder.quoted_name())
            indexed = snapshot.index.live_uids.get(card.folder.path, {}).get(card.uid) if snapshot else None
            archive_id = indexed.id if indexed and indexed.uid_validity == card.uid_validity and any(
                (r.folder, r.uid_validity, r.uid) == (card.folder.path, card.uid_validity, card.uid)
                for r in links[indexed.id]
            ) else None
        else:
            archive_id = message.archive_id
            email = emails.get(archive_id)
            if email is None or email.archive_trashed_at is not None:
                raise HTTPException(409, detail={"code": "stale_source"})
            matches = [r for r in links[archive_id] if message.folder is None or message.folder == r.folder]
            location = None
            digest = Path(email.raw_archive_path or "").stem
            if len(matches) == 1 and is_original_sha256(digest):
                r = matches[0]
                location = live_location(catalog, r.folder, r.uid_validity, r.uid, digest=digest)

        if archive_id in seen_archive or archive_id not in emails or emails[archive_id].archive_trashed_at is not None:
            archive_id = None
        if archive_id is not None:
            seen_archive.add(archive_id)
        if location:
            identity = (location["folder"], location["epoch"], location["uid"])
            if identity in seen_live:
                location = None
            seen_live.add(identity)
        token = secrets.token_urlsafe(24)
        db.add(MessageTrashItem(token=token, owner=owner, expires=now + SELECTION_TTL,
                                archive_id=archive_id, location=location))
        result.append({"token": token, "archive": archive_id is not None, "imap": location is not None})
    await db.commit()
    return {"archive_count": len(seen_archive), "imap_count": len(seen_live),
            "imap_available": catalog is not None, "items": result}


async def apply_archive(db, tokens):
    if not tokens:
        return False
    items = list(await db.scalars(select(MessageTrashItem).where(
        MessageTrashItem.token.in_(tokens),
    ).order_by(MessageTrashItem.token).with_for_update().execution_options(populate_existing=True)))
    pending = {item.archive_id for item in items if not item.archive_done}
    emails = await db.scalars(select(Email).options(load_only(Email.id, Email.archive_trashed_at)).where(
        Email.id.in_(pending),
    ).order_by(Email.id).with_for_update())
    changed = False
    timestamp = datetime.now(UTC)
    for email in emails:
        if email.archive_trashed_at is None:
            email.archive_trashed_at = timestamp
            changed = True
    for item in items:
        item.archive_done = True
    # A replay after the owner has restored the message must never trash it again.
    await db.commit()
    return changed


async def record_move(db, location, receipt):
    link = await db.scalar(select(EmailMailbox).where(
        EmailMailbox.folder == location["folder"], EmailMailbox.uid_validity == location["epoch"],
        EmailMailbox.uid == location["uid"],
    ).with_for_update())
    if link:
        # An IMAP trash operation is not an archive filing action. Retain the
        # original folder even if this message predates membership tracking.
        membership = await db.get(ArchivedFolderMembership, (link.email_id, link.folder))
        if membership is None:
            await remember_folder(db, link.email_id, link.folder, link.is_read)
        else:
            membership.last_live_epoch = None
        link.folder = location["trash"]
        link.uid_validity = receipt.destination_uidvalidity
        link.uid = receipt.destination_uid
        link.last_seen_at = datetime.now(UTC)


async def apply_imap_item(db, token, journal, journal_account, deadline):
    item = await db.get(MessageTrashItem, token, populate_existing=True)
    if item.imap_status != "pending":
        return item.imap_status
    if asyncio.get_running_loop().time() >= deadline or not (settings.imap_enabled and settings.imap_move_enabled):
        return "failed"
    loc = item.location
    identity = (journal_account, loc["folder"], loc["epoch"], loc["uid"])
    if (loc["epoch"], loc["uid"]) in workspace_move.unresolved_pairs(journal, journal_account):
        return "unknown"
    if journal.execute("SELECT COUNT(*) FROM unresolved").fetchone()[0] >= workspace_move.MAX_UNRESOLVED:
        return "failed"
    # This gate and write-ahead reservation are shared with normal folder MOVE.
    # Neither a lost HTTP response nor a crash may issue a second uncertain MOVE.
    journal.execute("INSERT INTO unresolved VALUES (?, ?, ?, ?)", identity)
    item.imap_status = "unknown"
    await db.commit()
    protocol = None
    try:
        async with asyncio.timeout_at(deadline), workspace.imap_session(timeout_seconds=None) as client:
            protocol = client.client.protocol
            receipt = await client.trash_message(loc)
    except IMAPMoveError as exc:
        status = "unknown" if exc.code == "move_uncertain" else "failed"
    except Exception:
        status = "unknown" if protocol and protocol.move_send_attempted else "failed"
    else:
        await record_move(db, loc, receipt)
        status = "done"
    if status != "unknown":
        item.imap_status = "pending" if status == "failed" else "done"
        await db.commit()
        journal.execute("DELETE FROM unresolved WHERE account=? AND folder=? AND validity=? AND uid=?", identity)
    return status


@router.post("/apply")
async def apply(change: Apply, request: Request, db: AsyncSession = Depends(get_db)):
    tokens = [c.token for c in change.items]
    results = {t: {"token": t, "archive": "skipped", "imap": "skipped"} for t in tokens}
    if len(results) != len(tokens):
        raise HTTPException(422, detail={"code": "invalid_selection"})
    archive_tokens, imap_tokens = [], []
    async with workspace_move.archive_move_slot():
        rows = {r.token: r for r in await db.scalars(select(MessageTrashItem).where(
            MessageTrashItem.token.in_(tokens), MessageTrashItem.owner == owner_key(),
            MessageTrashItem.expires >= int(time.time()),
        ))}
        if len(rows) != len(tokens):
            raise HTTPException(409, detail={"code": "preview_expired"})
        for choice in change.items:
            row = rows[choice.token]
            use_archive = choice.archive and change.scope in ("archive", "both")
            use_imap = choice.imap and change.scope in ("imap", "both")
            if (use_archive and row.archive_id is None) or (use_imap and not row.location):
                raise HTTPException(422, detail={"code": "invalid_selection"})
            if use_archive:
                archive_tokens.append(choice.token)
            if use_imap:
                imap_tokens.append(choice.token)
        if not (archive_tokens or imap_tokens):
            raise HTTPException(422, detail={"code": "invalid_selection"})
        locations = {t: rows[t].location for t in imap_tokens}
        try:
            changed = await apply_archive(db, archive_tokens)
        except SQLAlchemyError:
            await db.rollback()
            changed, archive_status = False, "failed"
        else:
            archive_status = "done"
        for token in archive_tokens:
            results[token]["archive"] = archive_status
        if imap_tokens:
            account = hashlib.sha256(workspace._move_account_identity()).hexdigest()
            deadline = asyncio.get_running_loop().time() + workspace_move.CONFIRM_SECONDS
            for token in imap_tokens:
                results[token]["imap"] = "failed"
            try:
                with workspace_move.operation_slot() as (journal, _):
                    for token in imap_tokens:
                        results[token]["imap"] = await apply_imap_item(db, token, journal, account, deadline)
            except HTTPException as exc:
                if exc.status_code not in (409, 503):
                    raise
            finally:
                wakeup = getattr(request.app.state, "archive_wakeup", None)
                if wakeup is not None:
                    wakeup.set()
        moved = {path for t in imap_tokens if results[t]["imap"] == "done"
                 for path in (locations[t]["folder"], locations[t]["trash"])}
        if changed or moved:
            snapshot = workspace_archive.current(db)
            try:
                await workspace_archive.refresh_visibility(db, moved_folders=moved.intersection(snapshot.coverage) if snapshot else ())
            finally:
                mail_events.changed()
    return {"results": list(results.values())}
