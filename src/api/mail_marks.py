"""Favorites across the mailbox and local marks on an exact live card."""
from datetime import UTC, datetime
from typing import Annotated
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field, model_validator
from sqlalchemy import func, null, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from src.api import workspace
from src.api.compose import Input, require_owner_session
from src.api.workspace_reader import read_body_selector, read_flag_key
from src.config import settings
from src.db import Email, EmailMailbox, get_db
from src.db.archive_models import LiveMailMark
from src.db.models import FollowUp
from src.mail.archive import archive_folder_lock
from src.mail.archive_workspace import archived_read_state, workspace_archive
from src.mail.events import mail_events
from src.mail.imap_move import listed_mailbox, IMAPMoveError
from src.mail.message_marks import account_key, batches, change_flag, load_marks, unlinked_mark
from src.mail.attachment_indicators import attachment_ids, attachment_messages, live_members

router = APIRouter(route_class=workspace.MoveRoute)


class Change(Input):
    read_binding: Annotated[str, Field(min_length=1, max_length=8192)]
    is_favorite: bool | None = None
    is_important: bool | None = None
    follow_up: FollowUp | None = None

    @model_validator(mode="after")
    def one_mark(self):
        if (len(self.model_fields_set - {"read_binding"}) != 1
                or "is_favorite" in self.model_fields_set and self.is_favorite is None
                or "is_important" in self.model_fields_set and self.is_important is None):
            raise ValueError("Select exactly one mark")
        return self


@router.patch("/message-marks", dependencies=[Depends(require_owner_session)])
async def set_live_mark(change: Change, db: AsyncSession = Depends(get_db)):
    card = read_body_selector(change.read_binding, read_flag_key())
    if card is None or not settings.imap_enabled:
        raise HTTPException(409, detail={"code": "stale_source"})
    # Check the displayed account, exact wire folder, epoch and UID before binding
    # local state. No IMAP flag, body or read state is changed by marking a message.
    async with archive_folder_lock:
        archive_folder_lock.affect(card.folder.path)
        try:
            async with workspace.imap_session() as client:
                _, folders = await client.list_reader_folders(discover_move=False)
                folder = listed_mailbox(folders, card.folder.path)
                if folder.quoted_name() != card.folder.quoted_name() or (
                    await client.examine_reader_folder(folder))[0] != card.uid_validity:
                    raise HTTPException(409, detail={"code": "stale_source"})
                headers = await client.browse_folder_uid_headers([card.uid])
                if len(headers) != 1 or headers[0].uid != card.uid or not client.reader_identity_intact:
                    raise HTTPException(409, detail={"code": "stale_source"})
        except IMAPMoveError as exc:
            raise HTTPException(409, detail={"code": "stale_source"}) from exc
        location = (card.folder.path, card.uid_validity, card.uid)
        row = await db.scalar(select(Email).options(load_only(Email.id, Email.is_favorite, Email.is_important, Email.follow_up)).join(EmailMailbox).where(
            EmailMailbox.folder == location[0], EmailMailbox.uid_validity == location[1],
            EmailMailbox.uid == location[2]).with_for_update())
        email_id = row.id if row else None
        key = (account_key(), *location)
        if row is None:
            row = await db.get(LiveMailMark, key)
            if row is None:
                header = headers[0]
                row = LiveMailMark(account=key[0], folder=location[0], epoch=location[1], uid=location[2],
                                   is_favorite=False, is_important=False, subject=header.subject[:500], sender=header.sender[:255],
                                   received_at=header.received_at or datetime.now(UTC), unread=header.unread)
                db.add(row)
        if "is_favorite" in change.model_fields_set:
            row.is_favorite = change.is_favorite
        elif "is_important" in change.model_fields_set:
            row.is_important = change.is_important
        else:
            change_flag(row, change.follow_up)
        result = {"id": email_id, "is_favorite": row.is_favorite, "is_important": row.is_important,
                  "follow_up": row.follow_up}
        if (email_id is None and not row.is_favorite and not row.is_important
                and not row.follow_up and row.changed_at is None):
            if row in db.new:
                db.expunge(row)
            else:
                await db.delete(row)
        await db.commit()
        if email_id:
            workspace_archive.follow_up_changed(email_id)
        mail_events.changed()
    return result


async def favorite_rows(db, *, owner, live, path=None, query="", unread=False, important=False):
    marks = await load_marks(db, owner=owner, live=live)
    selected = marks.important if important else marks.favorites
    # The global Important counter counts letters. Keep one exact entry point
    # per mark, while folder filters and Favorites still return whole threads.
    per_message = important and path is None
    if not selected:
        return []
    snapshot = await workspace_archive.for_read(db, allow_cold=True)
    if snapshot and snapshot.index is None:
        raise HTTPException(503, detail="Archive folder index exceeds its configured capacity")
    query = query.strip().casefold()
    rows = []
    seen = set()
    def add(anchor, ids, members, *, anchor_id, folder, uid, validity, revision=None, **extra):
        any_unread = any(not member.is_read for member in members)
        search_text = " ".join(f"{m.subject or ''} {m.sender}" for m in members)
        if (unread and not any_unread) or (query and query not in search_text.casefold()):
            return
        rows.append(dict(anchor_id=anchor_id, folder=folder, uid=uid, uid_validity=validity,
                         subject=anchor.subject or "(Без темы)", sender=anchor.sender, received_at=anchor.received_at,
                         unread=any_unread, search_text=search_text, message_count=len(ids), archive_revision=revision,
                         _members=members, **marks.summary(ids), **extra))
    if snapshot:
        idx = snapshot.index
        folder_by_path = {f.path: f for f in idx.folders}
        for aid in sorted(k for k in selected if isinstance(k, int) and k in idx.locations):
            locations = [l for l in idx.locations[aid] if not live or l.uid is not None]
            if not locations:
                continue
            loc = next((l for l in locations if l.folder == path), locations[0])
            group_path = path or loc.folder
            folder = folder_by_path.get(group_path)
            if not folder:
                continue
            ids = (aid,) if per_message else idx.groups[folder.by_cargo][aid]
            if ids in seen:
                continue
            members = list(live_members(idx, folder.path, ids)) if live else idx.members(folder.path, ids)
            eligible = [r for r in members if r.folder == folder.path and (not live or r.uid is not None)]
            if not eligible:
                continue
            seen.add(ids)
            anchor = max(eligible, key=lambda r: (r.received_at, r.id))
            add(anchor, ids, members, anchor_id=anchor.id, folder=folder.path, uid=anchor.uid,
                validity=anchor.uid_validity, revision=idx.revision(folder, anchor.id))
    # Older standalone records, server-only copies and the interval before the
    # first archive scan still have usable, concrete entry points.
    listed = {i for group in seen for i in group}
    remaining = {i for i in selected if isinstance(i, int) and i not in listed}
    if remaining:
        read = EmailMailbox.is_read if live else archived_read_state()
        query_rows = select(Email.id, Email.subject, Email.sender, Email.received_at, read.label("is_read"),
                            Email.thread_id, Email.is_archived, Email.raw_archive_path,
                            EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid)
        if live:
            query_rows = query_rows.join(EmailMailbox)
        else:
            query_rows = query_rows.outerjoin(EmailMailbox).where(Email.archive_trashed_at.is_(None))
        if path:
            query_rows = query_rows.where(EmailMailbox.folder == path)
        legacy_threads = {}
        mark = Email.is_important if important else Email.is_favorite
        for r in await db.execute(query_rows.where(mark.is_(True)).order_by(Email.id, EmailMailbox.folder)):
            if r.id in remaining:
                remaining.remove(r.id)
                legacy = not live and not r.raw_archive_path
                if legacy and r.thread_id and not per_message:
                    legacy_threads[r.thread_id, r.is_archived] = r.id
                    continue
                key = f"thread-{r.thread_id}" if r.thread_id else f"email-{r.id}"
                extra = {"legacy_key": key, "legacy_archived": r.is_archived} if legacy else {}
                add(r, (r.id,), [r], anchor_id=r.id, folder=r.folder if live else None,
                    uid=r.uid, validity=r.uid_validity, **extra)
        for batch in batches({tid for tid, _ in legacy_threads}):
            members = defaultdict(list)
            for r in await db.execute(select(Email.id, Email.subject, Email.sender, Email.received_at, archived_read_state().label("is_read"),
                                             Email.thread_id, Email.is_archived).where(Email.thread_id.in_(batch),
                                                Email.archive_trashed_at.is_(None))):
                members[r.thread_id, r.is_archived].append(r)
            for (tid, archived), group in members.items():
                if (tid, archived) in legacy_threads:
                    anchor = max(group, key=lambda row: (row.received_at, row.id))
                    add(anchor, [m.id for m in group], group, anchor_id=legacy_threads[tid, archived], folder=None,
                        uid=None, validity=None, legacy_key=f"thread-{tid}", legacy_archived=archived)
    catalog = workspace_archive.verified_catalog(db) if important and live else None
    for r in marks.pending:
        if not _current_epoch(catalog, r.folder, r.epoch):
            continue
        key = r.folder, r.epoch, r.uid
        if key not in selected or (path and r.folder != path) or (unread and not r.unread):
            continue
        search_text = f"{r.subject} {r.sender}"
        if not query or query in search_text.casefold():
            rows.append(dict(anchor_id=None, folder=r.folder, uid=r.uid, uid_validity=r.epoch, subject=r.subject,
                             sender=r.sender, received_at=r.received_at, unread=r.unread, search_text=search_text,
                             message_count=1, **marks.summary([key])))
    rows.sort(key=lambda r: (r["received_at"].replace(tzinfo=UTC) if r["received_at"].tzinfo is None
                            else r["received_at"], r["anchor_id"] or 0, r["folder"] or "", r["uid"] or 0), reverse=True)
    return rows


async def annotate_favorite_page(db, page):
    files = await attachment_ids(db, (m.id for row in page for m in row.get("_members", ())))
    for row in page:
        row["attachment_messages"] = attachment_messages(row.pop("_members", ()), files)


@router.get("/favorites")
async def list_favorites(request: Request, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                         q: str = Query("", max_length=200), unread: bool = False, live_only: bool = False,
                         db: AsyncSession = Depends(get_db)):
    rows = await favorite_rows(db, owner=getattr(request.state, "panel_cookie_authenticated", False),
                               live=live_only, unread=unread, query=q)
    page = rows[offset:offset + limit]
    await annotate_favorite_page(db, page)
    return {"threads": page, "total": len(rows), "has_more": offset + limit < len(rows)}


def _current_epoch(catalog, folder, epoch):
    marker = catalog.coverage.get(folder) if catalog else None
    return catalog is None or bool(marker and marker.validity == epoch)


@router.get("/important/count")
async def important_count(live_only: bool = False, db: AsyncSession = Depends(get_db)):
    """Count messages once, including pending server marks only in server mode."""
    query = select(func.count(), null().label("folder"), null().label("epoch")).select_from(Email).where(
        Email.is_important.is_(True))
    if live_only:
        mark, link = LiveMailMark, EmailMailbox
        query = query.where(select(link.id).where(link.email_id == Email.id).exists())
        pending = select(func.count(), mark.folder, mark.epoch).where(
            unlinked_mark(), mark.is_important.is_(True),
        ).group_by(mark.folder, mark.epoch)
        query = union_all(query, pending)
    else:
        query = query.where(Email.archive_trashed_at.is_(None))
    catalog = workspace_archive.verified_catalog(db) if live_only else None
    rows = await db.execute(query)
    return {"important_count": sum(n for n, folder, epoch in rows
                                   if not folder or _current_epoch(catalog, folder, epoch))}


@router.get("/important")
async def list_important(request: Request, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
                         q: str = Query("", max_length=200), unread: bool = False, live_only: bool = False,
                         db: AsyncSession = Depends(get_db)):
    rows = await favorite_rows(db, owner=getattr(request.state, "panel_cookie_authenticated", False),
                               live=live_only, unread=unread, query=q, important=True)
    page = rows[offset:offset + limit]
    await annotate_favorite_page(db, page)
    return {"threads": page, "total": len(rows), "has_more": offset + limit < len(rows),
            **await important_count(live_only, db)}
