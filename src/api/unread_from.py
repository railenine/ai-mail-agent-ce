"""One exact unread copy or an owner-confirmed range within a conversation."""
import asyncio
import time
from collections import defaultdict
from dataclasses import replace
from typing import Annotated, NamedTuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.archive_assist import ArchiveId, member_ids
from src.api.compose import require_owner_session
from src.api.workspace_read import deferred_reads, read_slot
from src.api.workspace_reader import read_body_selector, read_flag_key
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db
from src.db.archive_models import ExcludedMailbox
from src.mail.archive_guard import archive_folder_lock
from src.mail.archive_workspace import archive_read_locations, read_location_order, workspace_archive
from src.mail.conditional_threads import date_key
from src.mail.events import mail_events
from src.mail.imap_client import IMAPReaderMetadataUnavailable
from src.mail.imap_move import IMAPMoveError, listed_mailbox
from src.mail.message_marks import account_key, batches, owner_key
from src.mail.preview_signature import digest, sign, unpack

router = APIRouter(prefix="/unread-from", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
PURPOSE = b"unread-from/v1"
Binding = Annotated[str, Field(min_length=1, max_length=16384)]


class Scope(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    single: bool = False
    archive_id: ArchiveId | None = None
    thread_anchor: ArchiveId | None = None
    folder_path: workspace.MoveFolderPath | None = None
    agent_folder_id: ArchiveId | None = None
    read_bindings: list[Binding] | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def check_context(self):
        folders = (self.folder_path is not None) + (self.agent_folder_id is not None)
        if self.read_bindings:
            if self.archive_id or self.thread_anchor or folders or (self.single and len(self.read_bindings) != 1):
                raise ValueError("Mixed sources")
        elif self.single:
            if not self.archive_id or not self.folder_path or self.thread_anchor or self.agent_folder_id:
                raise ValueError("Single selection requires one archive copy")
        elif not self.archive_id or folders > 1 or (folders and not self.thread_anchor):
            raise ValueError("Missing or ambiguous archive context")
        return self


class Confirmation(Scope):
    token: Binding


class Target(NamedTuple):
    mid: int | None
    folder: str | None
    epoch: int | None
    uid: int | None
    wire: str | None = None
    missing_link: bool = False
    is_read: bool | None = None

    @property
    def location(self):
        return self.folder, self.epoch, self.uid


def changed():
    return HTTPException(409, detail="Переписка изменилась. Откройте её и повторите действие.")


async def archive_range(db, scope):
    if scope.single:
        # A list row identifies the displayed letter, never the whole group.
        ids, partial = [scope.archive_id], False
    else:
        ids, partial = await member_ids(db, scope.archive_id, scope)
    snapshot = (await workspace.folder_archive_for_read(db, scope.folder_path)
                if scope.folder_path else workspace_archive.current(db))
    index = snapshot.index if snapshot else None
    rows, order = {}, {}
    for batch in batches(ids):
        locations = archive_read_locations(batch)
        loc = locations.c
        # Physical threads use ArchiveIndex.members (folder, then descending
        # UID). Linked and agent threads use message_read_locations instead.
        preference = (loc.folder, loc.uid.desc()) if scope.folder_path else read_location_order(loc)
        query = select(
            Email.id, Email.received_at, Email.raw_archive_path, loc.folder, loc.uid_validity, loc.uid,
            loc.read_sync_pending, loc.is_read, Email.is_read.label("fallback_read"),
        ).outerjoin(locations, loc.email_id == Email.id).where(
            Email.id.in_(batch), Email.archive_trashed_at.is_(None)
        ).order_by(Email.id, *preference)
        for row in await db.execute(query):
            old = rows.get(row.id)
            if scope.single:
                if row.folder != scope.folder_path:
                    continue
                if old is not None:
                    raise changed()
            if old is None or (row.folder == scope.folder_path and old.folder != row.folder):
                rows[row.id] = row
    if len(rows) != len(ids):
        raise changed()
    if scope.folder_path:
        if not index or any(mid not in index.locations for mid in ids):
            raise changed()
        for cached in index.members(scope.folder_path, ids):
            row = rows[cached.id]
            if (row.folder, row.uid_validity, row.uid) != (cached.folder, cached.uid_validity, cached.uid):
                raise changed()
    if not scope.single and not scope.agent_folder_id:
        order = {mid: index.sent_dates[mid] for mid in ids if index and mid in index.sent_dates}
        # A cold archive or direct link can lack indexed dates. Use only the
        # original headers for those messages, never fetch a body over IMAP.
        unknown = [row for row in rows.values() if row.id not in order and row.raw_archive_path]
        if unknown:
            headers = await workspace._reader_headers(db, unknown)
            order.update((mid, h.sent_at) for mid, h in headers.items())
    ordered = sorted(rows.values(), key=lambda r: date_key(order.get(r.id) or r.received_at, r.id))
    start = next(i for i, row in enumerate(ordered) if row.id == scope.archive_id)
    return [Target(
        r.id, r.folder, r.uid_validity, r.uid,
        missing_link=r.uid is None and bool(r.read_sync_pending),
        is_read=r.fallback_read if r.is_read is None else r.is_read,
    ) for r in ordered[start:]], partial


async def targets(db, scope):
    if not scope.read_bindings:
        return await archive_range(db, scope)
    # Live-only readers have no durable thread identifier. Accept only the
    # specific signed IMAP copies shown in the client's range, never raw UIDs.
    snapshot = workspace_archive.current(db)
    rows, seen = [], set()
    for binding in scope.read_bindings:
        card = read_body_selector(binding, read_flag_key())
        if not card:
            raise changed()
        path = card.folder.path
        alias = snapshot.index.live_uids.get(path, {}).get(card.uid) if snapshot else None
        mid = alias.id if alias and alias.uid_validity == card.uid_validity else None
        row = Target(mid, path, card.uid_validity, card.uid, card.folder.wire_name.decode("utf-8"))
        if row.location in seen:
            raise changed()
        seen.add(row.location)
        rows.append(row)
    for batch in batches({row.mid for row in rows if row.mid}):
        links = await db.execute(select(EmailMailbox.email_id, EmailMailbox.folder, EmailMailbox.uid_validity,
                                        EmailMailbox.uid).where(EmailMailbox.email_id.in_(batch)))
        valid = set(map(tuple, links))
        if any(row.mid in batch and row[:4] not in valid for row in rows):
            raise changed()
    return rows, False


def fingerprint(scope, rows, partial):
    return digest([owner_key(), scope.model_dump(exclude={"token"}), rows, partial])


@router.post("/preview")
async def preview(scope: Scope, db: AsyncSession = Depends(get_db)):
    rows, partial = await targets(db, scope)
    claims = {"digest": fingerprint(scope, rows, partial), "expires": int(time.time()) + 300}
    return {"count": len(rows), "partial": partial, "token": sign(PURPOSE, claims)}


async def confirm_remote(rows, snapshot):
    groups = defaultdict(list)
    for row in rows:
        if row.uid is None:
            continue
        if row.wire is None:
            alias = snapshot.index.live_uids.get(row.folder, {}).get(row.uid) if snapshot else None
            if not alias or (alias.id, alias.uid_validity) != (row.mid, row.epoch):
                continue
        groups[row.folder, row.epoch].append(row)
    confirmed = set()
    if not groups or not settings.imap_enabled:
        return confirmed
    try:
        # One bounded session for the entire range, including cross-folder replies.
        async with workspace.imap_session(timeout_seconds=20) as client:
            _, folders = await client.list_reader_folders(discover_move=False)
            for (path, epoch), copies in groups.items():
                done = set()
                try:
                    folder = listed_mailbox(folders, path)
                    if any(r.wire and r.wire.encode() != (folder.wire_name or path.encode()) for r in copies):
                        continue
                    await client.mark_folder_uids_seen(folder, epoch, {r.uid for r in copies}, done, seen=False)
                except IMAPMoveError as exc:
                    if exc.code == "imap_unavailable":
                        raise
                    # A stale UID or missing folder must not skip valid replies elsewhere.
                finally:
                    confirmed.update(row for row in copies if row.uid in done)
    except (IMAPMoveError, HTTPException, ValueError, IMAPReaderMetadataUnavailable):
        pass  # Only independently confirmed batches are reflected locally.
    return confirmed


async def save(db, rows):
    members, links, excluded = defaultdict(set), defaultdict(set), defaultdict(set)
    for row in rows:
        if row.mid:
            if row.folder:
                members[row.folder].add(row.mid)
            if row.uid:
                links[row.folder, row.epoch].add(row.uid)
        else:
            excluded[row.folder, row.epoch].add(row.uid)
    ids = sorted({row.mid for row in rows if row.mid})
    for batch in batches(ids):
        await db.execute(update(Email).where(Email.id.in_(batch)).values(is_read=False))
    for path, mids in members.items():
        for batch in batches(mids):
            member = ArchivedFolderMembership
            await db.execute(update(member).where(member.folder == path, member.email_id.in_(batch)).values(is_read=False))
    for (path, epoch), uids in links.items():
        for batch in batches(uids):
            await db.execute(update(EmailMailbox).where(
                EmailMailbox.folder == path, EmailMailbox.uid_validity == epoch, EmailMailbox.uid.in_(batch)
            ).values(is_read=False))
    for (path, epoch), uids in excluded.items():
        for batch in batches(uids):
            await db.execute(update(ExcludedMailbox).where(
                ExcludedMailbox.account == account_key(), ExcludedMailbox.folder == path,
                ExcludedMailbox.uid_validity == epoch, ExcludedMailbox.uid.in_(batch)
            ).values(is_read=False))
    await db.commit()
    snapshot = workspace_archive.current(db)
    for row in rows:
        if row.mid:
            workspace_archive.read_changed(row.mid, {row.folder}, uid=row.uid, is_read=False)
        elif snapshot and (marker := snapshot.coverage.get(row.folder)):
            snapshot.coverage[row.folder] = replace(marker, digest=b"")
    if rows:
        mail_events.changed()
    return ids


@router.post("/apply")
async def apply(action: Confirmation, db: AsyncSession = Depends(get_db)):
    try:
        claims = unpack(PURPOSE, action.token)
    except (ValueError, UnicodeError) as exc:
        raise changed() from exc
    if claims["expires"] < time.time():
        raise changed()
    for attempt in range(2):
        async with read_slot():
            rows, partial = await targets(db, action)
            if claims["expires"] < time.time() or claims["digest"] != fingerprint(action, rows, partial):
                raise changed()
            locations = {row.location for row in rows if row.uid}
            pending = [event for event, location in deferred_reads.items() if location in locations]
            if not pending:
                archive_folder_lock.affect(*(row.folder for row in rows if row.folder))
                synced = await confirm_remote(rows, workspace_archive.current(db))
                done = [r for r in rows if (r.uid is None and not r.missing_link) or r in synced]
                ids = await save(db, done)
                return {"count": len(done), "imap_failed": len(rows) - len(done), "archive_ids": ids,
                        "archive_copies": [dict(archive_id=r.mid, folder=r.folder) for r in done if r.mid],
                        "locations": [dict(folder=r.folder, uid_validity=r.epoch, uid=r.uid) for r in done if r.uid]}
            await db.rollback()
        # Deferred +Seen needs this same lock to commit. Wait outside it and
        # revalidate both the preview and the signed identities on re-entry.
        if attempt:
            break
        try:
            async with asyncio.timeout(12):
                await asyncio.gather(*(event.wait() for event in pending))
        except TimeoutError:
            break
    raise HTTPException(503, detail="Ещё сохраняется отметка прочтения. Повторите действие через несколько секунд.")
