"""One owner task per flagged original, independent of how many folders expose it."""

from collections import Counter, defaultdict
from datetime import UTC
from hashlib import sha256
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import and_, func, null, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import Input, require_owner_session
from src.config import settings
from src.db import Email, EmailMailbox, get_db
from src.db.archive_models import LiveMailMark
from src.db.models import FollowUp
from src.mail.archive import archive_folder_lock
from src.mail.archive_workspace import archive_read_locations, read_location_order, workspace_archive
from src.mail.attachment_indicators import attachment_ids
from src.mail.events import mail_events
from src.mail.imap_move import IMAPMoveError, listed_mailbox
from src.mail.message_marks import account_key, batches, change_flag, flag_values, load_marks, unlinked_mark

router = APIRouter(prefix="/flag-tasks", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])


def _utc(value):
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _legacy_version(key, status):
    # Stable for an untouched pre-upgrade flag without modifying rows on GET.
    # Every subsequent assignment (including remove/re-add) writes a fresh UUID.
    return sha256(f"legacy-flag:{key}:{status}".encode()).hexdigest()[:32]


def _flag_details(row, key):
    return dict(flagged_at=_utc(row.flagged_at) if row.flagged_at else None,
                changed_at=_utc(row.changed_at) if row.changed_at else None,
                version=row.flag_version or _legacy_version(key, row.follow_up))


def _live_key(folder, epoch, uid):
    location = json.dumps([account_key(), folder, epoch, uid], separators=(",", ":"))
    return "imap-" + sha256(location.encode()).hexdigest()


def _current(catalog, path, epoch):
    marker = catalog.coverage.get(path) if catalog else None
    return catalog is None or bool(marker and marker.validity == epoch)


def _pending():
    # The importer promotes marks to Email atomically. A matching archived
    # location always wins, even if an obsolete pending row was left behind.
    mark, link = LiveMailMark, EmailMailbox
    return select(mark).outerjoin(link, and_(
        mark.folder == link.folder, mark.epoch == link.uid_validity, mark.uid == link.uid,
    )).where(mark.account == account_key(), mark.follow_up.is_not(None), link.id.is_(None))


async def _locations(db, ids):
    copies = defaultdict(list)
    for batch in batches(ids):
        locations = archive_read_locations(batch)
        loc = locations.c
        for row in await db.execute(select(locations).order_by(*read_location_order(loc))):
            copies[row.email_id].append(row)
    return copies


async def _legacy_threads(db, rows):
    groups = defaultdict(list)
    thread_ids = {row.thread_id for row in rows if row.legacy and row.thread_id}
    for batch in batches(thread_ids):
        query = select(Email.id, Email.thread_id, Email.is_archived, Email.received_at).where(
            Email.thread_id.in_(batch), Email.archive_trashed_at.is_(None))
        for item in await db.execute(query.order_by(Email.id)):
            groups[item.thread_id, item.is_archived].append(item)
    return groups


def _group(ids, dates):
    # A cargo conversation and a regular conversation can share their oldest
    # member while containing different replies. Compare the entire membership.
    key = sha256(json.dumps(sorted(ids)).encode()).hexdigest()
    return f"archive-{key}", ids, max(map(_utc, dates))


def _conversation(row, paths, index, legacy, cargo_paths, groups, *, require_group=False):
    """Match the cross-folder reader, not the current folder's local view."""
    if row.legacy and row.thread_id:
        group = legacy.get((row.thread_id, row.is_archived))
        if group:
            key = ("legacy", row.thread_id, row.is_archived)
            if key not in groups:
                groups[key] = _group([r.id for r in group], (r.received_at for r in group))
            return groups[key]
    if index and not row.legacy:
        cargo = bool(paths) and all(path in cargo_paths for path in paths)
        ids = index.groups.get(cargo, {}).get(row.id)
        if ids:
            key = (cargo, ids[0])
            if key not in groups:
                groups[key] = _group(ids, (index.title_headers[mid].received_at for mid in ids))
            return groups[key]
    if require_group and not row.legacy:
        # A missing or over-budget index is not proof of a one-message conversation.
        raise HTTPException(409, "Не удалось проверить переписку. Повторите анализ после синхронизации.")
    return _group([row.id], [row.received_at])


async def _has_unfiled_reply(db, index, members):
    """IDLE can commit a reply before the archive scanner assigns its first location."""
    identifiers = {ref for mid in members for ref in index.title_headers[mid].identifiers}
    if not identifiers:
        return False
    query = select(Email.imap_identifiers).where(
        Email.raw_archive_path.is_(None), Email.archive_trashed_at.is_(None),
        Email.imap_identifiers.is_not(None))
    stream = await db.stream_scalars(query.execution_options(yield_per=128))
    try:
        async for refs in stream:
            if refs and not identifiers.isdisjoint(refs):
                return True
    finally:
        await stream.close()
    return False


@router.get("/thread", response_model=workspace.FolderConversation)
async def flagged_thread(request: Request, email_id: int = Query(gt=0, le=2_147_483_647),
                         db: AsyncSession = Depends(get_db)):
    """Resolve the same grouping as the board, including confirmed sent copies."""
    snapshot = await workspace_archive.for_read(db, allow_cold=True)
    index = snapshot.index if snapshot else None
    if index:
        paths = {r.folder for r in (await _locations(db, [email_id]))[email_id]}
        cargo = bool(paths) and paths.issubset({f.path for f in index.folders if f.by_cargo})
        ids = index.groups.get(cargo, {}).get(email_id)
        if ids:
            locations, aliases = await workspace.message_read_locations(db, ids)
            messages = await workspace.archived_messages(
                db, locations, aliases=aliases, chronological=True, selected=email_id, sent_dates=index.sent_dates)
            if not any(item["archive_id"] == email_id for item in messages):
                raise HTTPException(404, detail="Archive message unavailable")
            marks = await load_marks(db, owner=True)
            return {
                **marks.summary(ids), "messages": messages,
                "partial": ids[0] in index.partial[cargo] or len(messages) != len(ids),
                "thread_subject": workspace.thread_subject([index.title_headers[i] for i in ids]),
                "archive_revision": index.revisions[cargo][ids[0]],
            }
    # The archive can be rebuilding or over capacity. The existing reader
    # still validates the exact selected message and its current locations.
    return await workspace.read_linked_thread(email_id=email_id, db=db, request=request)


@router.get("/count")
async def active_count(db: AsyncSession = Depends(get_db)):
    """Keep the navigation badge independent of the archive index and bodies."""
    active = ("todo", "in_progress")
    query = select(func.count(), null().label("folder"), null().label("epoch")).select_from(Email).where(
        Email.follow_up.in_(active), Email.archive_trashed_at.is_(None))
    if settings.imap_enabled:
        mark = LiveMailMark
        live = _pending().with_only_columns(func.count(), mark.folder, mark.epoch).where(
            mark.follow_up.in_(active)).group_by(mark.folder, mark.epoch)
        query = union_all(query, live)
    catalog = workspace_archive.verified_catalog(db)
    rows = await db.execute(query)
    return {"active": sum(n for n, folder, epoch in rows if not folder or _current(catalog, folder, epoch))}


@router.get("")
async def flag_tasks(db: AsyncSession = Depends(get_db)):
    return await _board(db)


async def _board(db: AsyncSession, *, only_archive_id=None):
    # Read pending marks first so that concurrent promotion cannot hide the
    # message between the two SELECTs. Never open an IMAP connection to list.
    pending = (await db.scalars(_pending())).all() if settings.imap_enabled and only_archive_id is None else []
    flagged = select(
        Email.id, Email.follow_up, Email.is_favorite, Email.is_important, Email.sender, Email.subject, Email.received_at,
        Email.flagged_at, Email.changed_at, Email.flag_version,
        Email.is_read, Email.is_archived, Email.thread_id, Email.raw_archive_path.is_(None).label("legacy"),
        func.substr(Email.body_text, 1, 240).label("preview"),
    ).where(Email.follow_up.is_not(None), Email.archive_trashed_at.is_(None))
    if only_archive_id is not None:
        flagged = flagged.where(Email.id == only_archive_id)
    rows = (await db.execute(flagged)).all()
    ids = [r.id for r in rows]
    copies = await _locations(db, ids)
    attachments = await attachment_ids(db, ids)
    legacy = await _legacy_threads(db, rows)
    confirming = only_archive_id is not None
    index = None
    if any(not r.legacy for r in rows):
        # A single-task confirmation runs under the archive commit and purge locks.
        snapshot = await workspace_archive.for_read(db, allow_cold=True, require_committed=confirming)
        index = snapshot.index if snapshot else None
    cargo_paths = {f.path for f in index.folders if f.by_cargo} if index else set()

    catalog = workspace_archive.verified_catalog(db)
    result = []
    groups = {}
    observed = set()
    for row in rows:
        locations = copies[row.id]
        paths = sorted({loc.folder for loc in locations})
        loc = locations[0] if locations else None
        links = [dict(folder=copy.folder, uid_validity=copy.uid_validity, uid=copy.uid)
                 for copy in locations if copy.uid is not None and _current(catalog, copy.folder, copy.uid_validity)]
        observed.update((copy["folder"], copy["uid_validity"], copy["uid"]) for copy in links)
        thread_key, members, activity = _conversation(
            row, paths, index, legacy, cargo_paths, groups, require_group=confirming)
        if confirming and not row.legacy and await _has_unfiled_reply(db, index, members):
            raise HTTPException(409, "Поступил ответ. Повторите анализ после синхронизации.")
        extra = {}
        if row.legacy:
            extra = dict(legacy_archived=row.is_archived,
                         legacy_key=f"thread-{row.thread_id}" if row.thread_id else f"email-{row.id}")
        key = f"archive-{row.id}"
        result.append(dict(
            key=key, archive_id=row.id, folder=loc.folder if loc else "",
            folders=paths, uid=loc.uid if loc else None, uid_validity=loc.uid_validity if loc else None,
            live_keys=links, subject=row.subject or "(Без темы)", sender=row.sender,
            received_at=_utc(row.received_at), unread=not (loc.is_read if loc else row.is_read),
            is_favorite=row.is_favorite, is_important=row.is_important, has_attachments=row.id in attachments,
            preview=" ".join((row.preview or "").split()), follow_up=row.follow_up,
            thread_key=thread_key, thread_ids=members, activity_at=activity, **_flag_details(row, key), **extra,
        ))

    for row in pending:
        if (row.folder, row.epoch, row.uid) in observed:
            continue
        if not _current(catalog, row.folder, row.epoch):
            continue
        key = _live_key(row.folder, row.epoch, row.uid)
        result.append(dict(
            key=key, archive_id=None, folder=row.folder, folders=[row.folder], uid=row.uid, uid_validity=row.epoch,
            live_keys=[dict(folder=row.folder, uid=row.uid, uid_validity=row.epoch)],
            subject=row.subject or "(Без темы)", sender=row.sender, received_at=_utc(row.received_at),
            unread=row.unread, is_favorite=row.is_favorite, is_important=row.is_important, has_attachments=False, preview="", follow_up=row.follow_up,
            thread_key=key, thread_ids=[], activity_at=_utc(row.received_at), **_flag_details(row, key),
        ))
    result.sort(key=lambda item: (item["received_at"], item["key"]), reverse=True)
    # A heavily flagged thread may contain thousands of messages. Return
    # repeated memberships just once instead of a quadratic list of IDs.
    counts = Counter(item["thread_key"] for item in result)
    shared = {}
    for item in result:
        key = item["thread_key"]
        if counts[key] > 1:
            shared.setdefault(key, item["thread_ids"])
            item["thread_ids"] = []
    return {"items": result, "thread_members": shared}


UID = Annotated[int, Field(gt=0, le=4_294_967_295)]


class PendingUpdate(Input):
    key: str = Field(pattern=r"^imap-[a-f0-9]{64}$")
    folder: str = Field(min_length=1, max_length=1024)
    uid_validity: UID
    uid: UID
    follow_up: FollowUp | None


def _stale():
    return HTTPException(409, detail={"code": "stale_source"})


async def _verify_pending(path, epoch, uid):
    # Under the archive lock, match the reader's exact server-listed folder,
    # UIDVALIDITY and UID. This is read-only on the wire.
    archive_folder_lock.affect(path)
    try:
        async with workspace.imap_session() as client:
            _, folders = await client.list_reader_folders(discover_move=False)
            folder = listed_mailbox(folders, path)
            if (await client.examine_reader_folder(folder))[0] != epoch:
                raise _stale()
            headers = await client.browse_folder_uid_headers([uid])
            if len(headers) != 1 or headers[0].uid != uid or not client.reader_identity_intact:
                raise _stale()
    except IMAPMoveError:
        raise _stale() from None


async def complete_if_current(db: AsyncSession, task: dict, expected_version: str) -> bool:
    """Complete one active flag from flag_tasks in a dedicated session, exactly once."""
    status, key, email_id = task["follow_up"], task["key"], task["archive_id"]
    if status not in ("todo", "in_progress") or not expected_version or task["version"] != expected_version:
        return False

    async def complete(model, *identity):
        version = (model.flag_version.is_(None) if expected_version == _legacy_version(key, status)
                   else model.flag_version == expected_version)
        result = await db.execute(update(model).where(
            *identity, model.follow_up == status, version,
        ).values(**flag_values(status, "done")).execution_options(synchronize_session=False))
        if result.rowcount != 1:
            await db.rollback()
            return False
        await db.commit()
        if email_id is not None:
            workspace_archive.follow_up_changed(email_id)
        mail_events.changed()
        return True

    if email_id is not None:
        if key != f"archive-{email_id}":
            return False
        conditions = [Email.id == email_id, Email.archive_trashed_at.is_(None)]
        if task.get("new_email_id") is not None:
            # Archive trash can be committed independently of the IMAP writer.
            # Check reply visibility again in the compare-and-set statement.
            reply = Email.__table__.alias()
            conditions.append(select(reply.c.id).where(
                reply.c.id == task["new_email_id"], reply.c.archive_trashed_at.is_(None)).exists())
        return await complete(Email, *conditions)
    path, epoch, uid = task["folder"], task["uid_validity"], task["uid"]
    if not settings.imap_enabled or key != _live_key(path, epoch, uid):
        return False
    async with archive_folder_lock:
        await _verify_pending(path, epoch, uid)
        mark = LiveMailMark
        return await complete(mark, unlinked_mark(), mark.folder == path, mark.epoch == epoch, mark.uid == uid)


@router.patch("")
async def set_pending_flag(change: PendingUpdate, db: AsyncSession = Depends(get_db)):
    """Only update an existing local mark. Never recreate a disappeared UID."""
    path, epoch, uid = change.folder, change.uid_validity, change.uid
    if not settings.imap_enabled or change.key != _live_key(path, epoch, uid):
        raise _stale()
    async with archive_folder_lock:
        await _verify_pending(path, epoch, uid)
        mark = LiveMailMark
        row = await db.scalar(_pending().where(mark.folder == path, mark.epoch == epoch,
                                              mark.uid == uid).with_for_update(of=mark))
        if row is None:
            raise _stale()
        favorite = row.is_favorite
        if change_flag(row, change.follow_up):
            await db.commit()
            mail_events.changed()
        return {"id": None, "follow_up": change.follow_up, "is_favorite": favorite}
