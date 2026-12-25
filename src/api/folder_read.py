"""Confirm and mark exactly the unread copies of a single physical folder."""

import time
from dataclasses import replace
from typing import Annotated, Literal, NamedTuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import require_owner_session
from src.api.workspace_read import read_slot
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db
from src.db.archive_models import ExcludedMailbox
from src.mail.archive_guard import archive_folder_lock
from src.mail.archive_workspace import archive_read_locations, workspace_archive
from src.mail.events import mail_events
from src.mail.imap_move import IMAPMoveError, listed_mailbox
from src.mail.imap_client import IMAPReaderMetadataUnavailable
from src.mail.message_marks import account_key, owner_key
from src.mail.preview_signature import digest, sign, unpack

router = APIRouter(prefix="/folder-read", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
PURPOSE = b"mark-folder-read/v1"


class Scope(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    path: workspace.MoveFolderPath
    source: Literal["archive", "imap"]


class Confirmation(Scope):
    token: Annotated[str, Field(min_length=1, max_length=16384)]


def changed():
    return HTTPException(409, detail="Папка изменилась. Откройте подтверждение ещё раз.")

class Copy(NamedTuple):
    mid: int
    epoch: int
    uid: int
    missing_link: bool = False


async def archive_rows(db, path, limit=None):
    loc = archive_read_locations().c
    query = select(loc.email_id, loc.uid_validity, loc.uid, loc.read_sync_pending).join(Email, Email.id == loc.email_id).where(
        loc.folder == path, loc.is_read.is_(False), Email.archive_trashed_at.is_(None))
    if limit is not None:
        query = query.where(loc.email_id <= limit)
    return sorted(Copy(row.email_id, row.uid_validity or 0, row.uid or 0, bool(row.read_sync_pending))
                  for row in await db.execute(query))


async def remote_folder(client, path):
    _, folders = await client.list_reader_folders(discover_move=False)
    return listed_mailbox(folders, path)


async def imap_targets(path, limit=None):
    if not settings.imap_enabled:
        raise HTTPException(503, detail="Нет соединения с IMAP.")
    try:
        async with workspace.imap_session() as client:
            folder = await remote_folder(client, path)
            epoch, uids = await client.folder_unread_uids(folder)
            return epoch, sorted(uid for uid in uids if limit is None or uid <= limit)
    except (IMAPMoveError, ValueError, IMAPReaderMetadataUnavailable) as exc:
        raise changed() from exc


@router.post("/preview")
async def preview(scope: Scope, db: AsyncSession = Depends(get_db)):
    if scope.source == "archive":
        rows = await archive_rows(db, scope.path)
        ids = {row[0] for row in rows}
        epoch = None
    else:
        epoch, rows = await imap_targets(scope.path)
        ids = rows
    claims = {**scope.model_dump(), "owner":owner_key(), "expires":int(time.time()) + 300,
              "until":max(ids, default=0), "digest":digest(rows), "epoch":epoch}
    return {"count":len(ids), "token":sign(PURPOSE, claims)}


async def confirm_remote(path, epoch, uids):
    confirmed = set()
    if not settings.imap_enabled:
        return confirmed
    try:
        async with workspace.imap_session(timeout_seconds=65) as client:
            folder = await remote_folder(client, path)
            await client.mark_folder_uids_seen(folder, epoch, uids, confirmed)
    except (IMAPMoveError, HTTPException, ValueError, IMAPReaderMetadataUnavailable):
        pass  # Only independently verified batches can be reflected in the archive.
    return confirmed


async def save_rows(db, path, rows, synced):
    """Keep SQL statement size bounded; update only the named folder membership."""
    epochs = {r.mid:r.epoch for r in rows}
    ids = sorted(epochs)
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset+400]
        member = ArchivedFolderMembership
        existing = set(await db.scalars(select(member.email_id).where(member.folder == path, member.email_id.in_(batch))))
        await db.execute(update(member).where(member.folder == path, member.email_id.in_(batch)).values(is_read=True))
        db.add_all(member(email_id=mid, folder=path, is_read=True, last_live_epoch=epochs[mid] or None)
                   for mid in batch if mid not in existing)
        await db.execute(update(Email).where(Email.id.in_(batch)).values(is_read=True))
    for epoch, uids in synced.items():
        ordered = sorted(uids)
        for offset in range(0, len(ordered), 400):
            await db.execute(update(EmailMailbox).where(EmailMailbox.folder == path, EmailMailbox.uid_validity == epoch,
                EmailMailbox.uid.in_(ordered[offset:offset+400])).values(is_read=True))
    await db.commit()
    pending = {}
    for r in rows:
        if r.missing_link or (r.uid and r.uid not in synced.get(r.epoch, ())):
            pending.setdefault(r.mid, set()).add((path, r.uid or None))
    for mid in ids:
        workspace_archive.read_changed(mid, {path}, pending=pending.get(mid, ()))
    mail_events.changed()
    return len(pending)


@router.post("/apply")
async def apply(action: Confirmation, db: AsyncSession = Depends(get_db)):
    try:
        claims = unpack(PURPOSE, action.token)
    except (ValueError, UnicodeError) as exc:
        raise changed() from exc
    if (claims["owner"] != owner_key() or claims["expires"] < time.time()
            or claims["path"] != action.path or claims["source"] != action.source):
        raise changed()
    path, until = action.path, claims["until"]
    async with read_slot():
        archive_folder_lock.affect(path)
        snapshot = workspace_archive.current(db)
        synced = {}
        if action.source == "imap":
            epoch, uids = await imap_targets(path, until)
            if epoch != claims["epoch"] or digest(uids) != claims["digest"]:
                raise changed()
            confirmed = await confirm_remote(path, epoch, set(uids)) if uids else set()
            aliases = snapshot.index.live_uids.get(path, {}) if snapshot else {}
            rows = [Copy(aliases[uid].id, epoch, uid) for uid in confirmed if uid in aliases and aliases[uid].uid_validity == epoch]
            synced[epoch] = {r.uid for r in rows}
            excluded = sorted(confirmed - synced[epoch])
            for start in range(0, len(excluded), 400):
                result = await db.execute(update(ExcludedMailbox).where(
                    ExcludedMailbox.account == account_key(), ExcludedMailbox.folder == path,
                    ExcludedMailbox.uid_validity == epoch, ExcludedMailbox.uid.in_(excluded[start:start+400]),
                ).values(is_read=True))
                if result.rowcount and snapshot and (marker := snapshot.coverage.get(path)):
                    snapshot.coverage[path] = replace(marker, digest=b"")
            count, pending = len(confirmed), len(uids) - len(confirmed)
        else:
            rows = await archive_rows(db, path, until)
            if digest(rows) != claims["digest"]:
                raise changed()
            aliases = snapshot.index.live_uids.get(path, {}) if snapshot else {}
            verified = {}
            for r in rows:
                alias = aliases.get(r.uid)
                if r.uid and alias and (alias.id, alias.uid_validity) == (r.mid, r.epoch):
                    verified.setdefault(r.epoch, set()).add(r.uid)
            for epoch, uids in verified.items():
                synced[epoch] = await confirm_remote(path, epoch, uids)
            count = len({row[0] for row in rows})
        archive_pending = await save_rows(db, path, rows, synced)
        if action.source == "archive":
            pending = archive_pending
    return {"count":count, "pending":pending}
