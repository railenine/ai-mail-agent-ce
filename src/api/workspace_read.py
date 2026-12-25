"""Explicit, single-message read actions for the archive and live panel readers."""

import asyncio
from dataclasses import replace
from contextlib import asynccontextmanager
from typing import Annotated
from weakref import WeakKeyDictionary

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from src.api import workspace
from src.api.workspace_reader import LiveCard, read_body_selector, read_flag_key
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db
from src.db.archive_models import ExcludedMailbox
from src.mail.message_marks import account_key
from src.mail.archive_guard import ArchiveLock
from src.mail.archive import archive_folder_lock
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.imap_move import IMAPMoveError, listed_mailbox

router = APIRouter(route_class=workspace.MoveRoute)
# Leave room for IMAP and database work within the panel proxy timeout (120s).
READ_QUEUE_SECONDS = 60


class ArchiveRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    archive_id: Annotated[int, Field(gt=0, le=2_147_483_647)]
    folder: workspace.MoveFolderPath | None = None


class LiveRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    read_binding: Annotated[str, Field(min_length=1, max_length=16384)]


def stale():
    return HTTPException(409, detail="Положение письма изменилось. Откройте его снова.")


async def live_seen(card: LiveCard):
    if not settings.imap_enabled:
        raise HTTPException(503, detail="Нет соединения с IMAP. Отметку можно повторить.")
    try:
        async with workspace.imap_session() as client:
            await client.mark_folder_uid_seen(card.folder, card.uid_validity, card.uid)
    except IMAPMoveError as exc:
        if exc.code in {"imap_unavailable", "source_not_read_write"}:
            raise HTTPException(503, detail="Сервер не подтвердил отметку прочтения.") from exc
        raise stale() from exc


# A later explicit unread must not be overtaken by a deferred +Seen STORE.
# The background task owns its event so abandoned responses leave no stale entries.
deferred_reads = WeakKeyDictionary()


async def tracked_archive_read(sessions, email_id, card, done):
    try:
        await finish_archive_read(sessions, email_id, card)
    finally:
        done.set()
        deferred_reads.pop(done, None)


async def finish_archive_read(sessions, email_id, card):
    """The slow STORE runs after the archive commit, outside the scanner lock."""
    try:
        await live_seen(card)
    except HTTPException:
        # Retained membership stays read; the reader exposes the existing retry action.
        mail_events.changed()
        return
    async with archive_folder_lock, sessions() as db:
        archive_folder_lock.affect(card.folder.path)
        link = await db.scalar(select(EmailMailbox).where(
            EmailMailbox.email_id == email_id, EmailMailbox.folder == card.folder.path,
            EmailMailbox.uid_validity == card.uid_validity, EmailMailbox.uid == card.uid))
        if link is not None:
            link.is_read = True
            await db.commit()
            workspace_archive.read_changed(email_id, {card.folder.path}, uid=card.uid)
    mail_events.changed()


async def mark_archive(action, db, snapshot, background=None):
    email = await db.scalar(select(Email).options(load_only(Email.id, Email.is_read)).where(
        Email.id == action.archive_id, Email.archive_trashed_at.is_(None),
    ).with_for_update())
    if email is None:
        raise HTTPException(404, detail="Письмо недоступно.")
    links = select(EmailMailbox).where(EmailMailbox.email_id == email.id)
    retained = select(ArchivedFolderMembership).where(ArchivedFolderMembership.email_id == email.id)
    if action.folder:
        links = links.where(EmailMailbox.folder == action.folder)
        retained = retained.where(ArchivedFolderMembership.folder == action.folder)
    links = list(await db.scalars(links))
    memberships = list(await db.scalars(retained))
    if action.folder and not links and not memberships:
        raise stale()

    # Persist the local read independently. The last confirmed server state is
    # kept in EmailMailbox; when the two differ the UI offers a sync retry.
    changed = not email.is_read or any(not row.is_read for row in memberships)
    email.is_read = True
    by_path = {row.folder: row for row in memberships}
    for row in memberships:
        row.is_read = True
    for link in links:
        if link.folder not in by_path:
            membership = ArchivedFolderMembership(email_id=email.id, folder=link.folder, is_read=True,
                                                   last_live_epoch=link.uid_validity)
            by_path[link.folder] = membership
            db.add(membership)
            changed = True
    status = "archive_only"
    if links or any(row.last_live_epoch is not None for row in memberships):
        status = "pending"
    if len(links) == 1 and snapshot:
        link = links[0]
        indexed = snapshot.index.live_uids.get(link.folder, {}).get(link.uid)
        if indexed and (indexed.id, indexed.uid_validity) == (email.id, link.uid_validity):
            try:
                physical = listed_mailbox(snapshot.folders, link.folder)
                card = LiveCard(physical, link.uid_validity, link.uid, False)
                if link.is_read:
                    status = "synced"
                elif background is not None:
                    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
                    done = asyncio.Event()
                    deferred_reads[done] = (link.folder, link.uid_validity, link.uid)
                    background.add_task(tracked_archive_read, sessions, email.id, card, done)
                    status = "syncing"
                else:
                    await live_seen(card)
                    changed = True
                    link.is_read = True
                    status = "synced"
            except (HTTPException, IMAPMoveError):
                pass  # The archive read is valid; the remote flag is unconfirmed.
    await db.commit()
    if changed:
        pending = {(link.folder, link.uid) for link in links if not link.is_read}
        linked_paths = {link.folder for link in links}
        pending.update((r.folder, None) for r in memberships if r.last_live_epoch is not None and r.folder not in linked_paths)
        workspace_archive.read_changed(email.id, set(by_path) or {None}, pending=pending)
        mail_events.changed()
    return status


async def mark_live(card, db, snapshot):
    await live_seen(card)
    # Live reads can work before the archive finishes scanning. Associate a
    # write with the local DB only when the current account's index agrees.
    indexed = snapshot.index.live_uids.get(card.folder.path, {}).get(card.uid) if snapshot else None
    if indexed and indexed.uid_validity == card.uid_validity:
        location = await db.scalar(select(EmailMailbox).where(
            EmailMailbox.email_id == indexed.id, EmailMailbox.folder == card.folder.path,
            EmailMailbox.uid_validity == card.uid_validity, EmailMailbox.uid == card.uid,
        ))
        if location:
            email = await db.get(Email, indexed.id, options=[load_only(Email.id, Email.is_read)])
            membership = await db.get(ArchivedFolderMembership, (indexed.id, card.folder.path))
            for row in (location, membership, email):
                if row is not None:
                    row.is_read = True
            await db.commit()
            workspace_archive.read_changed(indexed.id, {card.folder.path}, uid=card.uid)
    else:
        excluded = await db.get(ExcludedMailbox, (account_key(), card.folder.path, card.uid_validity, card.uid))
        if excluded and not excluded.is_read:
            excluded.is_read = True
            await db.commit()
            if snapshot and (marker := snapshot.coverage.get(card.folder.path)):
                snapshot.coverage[card.folder.path] = replace(marker, digest=b"")
    mail_events.changed()
    return "synced"


@asynccontextmanager
async def read_slot():
    # Keep one FIFO position for an explicit read throughout an ordinary scan.
    # A queue timeout cancels only the waiter, before any IMAP or DB mutation.
    try:
        async with asyncio.timeout(READ_QUEUE_SECONDS):
            await archive_folder_lock.acquire()
    except TimeoutError as exc:
        raise HTTPException(503, detail={"code": "read_sync_busy"}, headers={"Retry-After": "2"}) from exc
    try:
        yield
    finally:
        archive_folder_lock.release()


def verified_card(action: LiveRead):
    card = read_body_selector(action.read_binding, read_flag_key())
    if card is None:
        raise stale()
    return card


@router.post("/message-read")
async def mark_opened_message(action: ArchiveRead | LiveRead, request: Request, db: AsyncSession = Depends(get_db),
                              background: BackgroundTasks = None):
    if settings.app_auth_enabled and not request.state.panel_cookie_authenticated:
        raise HTTPException(403, detail="Войдите в почтовую панель.")
    if isinstance(action, LiveRead) and archive_folder_lock.locked():
        verified_card(action)  # Reject invalid bindings before they join the queue.
    async with read_slot():
        snapshot = workspace_archive.current(db)
        if isinstance(action, LiveRead):
            # The account or selector lifetime may have changed during the scan.
            card = verified_card(action)
            if isinstance(archive_folder_lock, ArchiveLock):
                archive_folder_lock.affect(card.folder.path)
            status = await mark_live(card, db, snapshot)
        else:
            if action.folder and isinstance(archive_folder_lock, ArchiveLock):
                archive_folder_lock.affect(action.folder)
            defer = background is not None and request.headers.get("prefer") == "respond-async"
            status = await mark_archive(action, db, snapshot, background if defer else None)
    return {"is_read": True, "imap": status}
