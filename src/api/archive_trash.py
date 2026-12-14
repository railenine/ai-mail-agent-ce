"""Read a deleted archive copy in the owner's panel."""

import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import SourceId, require_owner_session
from src.api.workspace_read import read_slot
from src.config import settings
from src.db import ArchivedFolderMembership, Email, get_db
from src.mail.archive_attachments import stored_original
from src.mail.archive_purge import SelectionChanged, purge_lock, purge_selection, retry_purge_cleanup
from src.mail.events import mail_events
from src.mail.reader_headers import UNKNOWN_HEADERS

router = APIRouter(prefix="/archive/trash", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
logger = logging.getLogger(__name__)


class PurgeItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: StrictInt = Field(gt=0, le=2_147_483_647)
    trashed_at: datetime

    @field_validator("trashed_at", mode="before")
    @classmethod
    def require_timestamp(cls, value):
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("Expected trash timestamp")
        return value


class PurgeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[PurgeItem] = Field(min_length=1, max_length=500)


@router.post("/purge")
async def purge_trash(change: PurgeSelection, db: AsyncSession = Depends(get_db)):
    selection = {item.id: item.trashed_at for item in change.items}
    if len(selection) != len(change.items):
        raise HTTPException(422, detail="Duplicate selection")
    # Share the bounded archive lock with scans and filing. Never issue an IMAP command.
    async with read_slot(), purge_lock:
        try:
            await purge_selection(db, settings.mail_storage_path, selection)
        except SelectionChanged as exc:
            raise HTTPException(409, detail="Archive trash changed") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(503, detail="Archive storage unavailable") from exc
        mail_events.changed()
        # Trashed rows were already hidden in the archive index. Their live
        # locators are still covered by the same snapshot and unread counts.
        try:
            pending = await retry_purge_cleanup(db, settings.mail_storage_path, list(selection))
        except Exception:
            logger.exception("Post-commit archive file cleanup deferred")
            await db.rollback()
            pending = True
        return {"deleted": len(selection), **({"cleanup_pending": True} if pending else {})}


class TrashDetail(BaseModel):
    message: workspace.FolderMessage
    folders: list[str]
    trashed_at: datetime


@router.get("/{email_id}", response_model=TrashDetail)
async def trash_detail(email_id: SourceId, db: AsyncSession = Depends(get_db)):
    email = await db.scalar(select(Email).where(Email.id == email_id, Email.archive_trashed_at.is_not(None)))
    if email is None:
        raise HTTPException(404, detail="Archive trash message not found")
    folders = (await db.scalars(select(ArchivedFolderMembership.folder).where(
        ArchivedFolderMembership.email_id == email_id,
    ).order_by(ArchivedFolderMembership.folder))).all()
    headers = (await workspace._reader_headers(db, [email])).get(email_id, UNKNOWN_HEADERS)
    original_path = await asyncio.to_thread(stored_original, settings.mail_storage_path, email.raw_archive_path)
    message = {
        **await workspace.archived_reader_content(email, headers),
        "uid": None, "folder": folders[0] if folders else None, "unread": not email.is_read,
        "sent_at": headers.sent_at or email.received_at, "original_available": original_path is not None,
    }
    return {"message": message, "folders": folders, "trashed_at": email.archive_trashed_at}


@router.get("/{email_id}/original")
async def trash_original(email_id: SourceId, db: AsyncSession = Depends(get_db)):
    return await workspace.original_response(db, email_id, trashed=True)


@router.get("/{email_id}/attachments/{part_id}")
async def trash_attachment(
    email_id: SourceId, part_id: int, original_sha256: str = "", db: AsyncSession = Depends(get_db),
):
    return await workspace.attachment_response(db, email_id, part_id, original_sha256, trashed=True)
