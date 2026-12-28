"""Email management endpoints."""

from datetime import UTC, datetime
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from src.api.compose import require_owner_session
from src.db import get_db
from src.db.models import Email, FollowUp
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.message_marks import change_flag, flag_values, task_version

router = APIRouter()


class EmailResponse(BaseModel):
    id: int
    message_id: str
    thread_id: Optional[int]
    subject: str | None
    sender: str
    recipients: List[str]
    body_text: str | None
    body_html: Optional[str]
    received_at: datetime
    is_read: bool
    is_archived: bool
    follow_up: FollowUp | None
    is_favorite: bool
    is_important: bool
    attachments_metadata: List[dict]

    class Config:
        from_attributes = True


class EmailListResponse(BaseModel):
    emails: List[EmailResponse]
    total: int
    page: int
    page_size: int


@router.get("/", response_model=EmailListResponse)
async def list_emails(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    is_read: Optional[bool] = None,
    is_archived: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """List emails with pagination and filters."""
    query = select(Email).where(Email.is_archived == is_archived, Email.archive_trashed_at.is_(None))

    if is_read is not None:
        query = query.where(Email.is_read == is_read)

    # Count total
    from sqlalchemy import func
    count_query = select(func.count()).select_from(query.subquery())
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Paginate
    query = query.order_by(Email.received_at.desc())
    query = query.offset((page - 1) * page_size).limit(page_size)

    result = await db.execute(query)
    emails = result.scalars().all()

    return EmailListResponse(
        emails=[EmailResponse.model_validate(e) for e in emails],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{email_id}", response_model=EmailResponse)
async def get_email(
    email_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Get a single email by ID."""
    result = await db.execute(select(Email).where(Email.id == email_id, Email.archive_trashed_at.is_(None)))
    email = result.scalar_one_or_none()

    if not email:
        raise HTTPException(status_code=404, detail="Email not found")

    return EmailResponse.model_validate(email)


@router.patch("/{email_id}/read")
async def mark_read(
    email_id: int,
    is_read: bool,
    db: AsyncSession = Depends(get_db),
):
    """Mark email as read or unread."""
    result = await db.execute(select(Email).where(Email.id == email_id, Email.archive_trashed_at.is_(None)))
    email = result.scalar_one_or_none()

    if not email:
        raise HTTPException(status_code=404, detail="Email not found")

    changed = email.is_read != is_read
    email.is_read = is_read
    await db.commit()
    if changed:
        workspace_archive.invalidate()
        mail_events.changed()

    return {"id": email_id, "is_read": is_read}


@router.patch("/{email_id}/archive")
async def archive_email(
    email_id: int,
    is_archived: bool,
    db: AsyncSession = Depends(get_db),
):
    """Archive or unarchive email."""
    result = await db.execute(select(Email).where(Email.id == email_id, Email.archive_trashed_at.is_(None)))
    email = result.scalar_one_or_none()

    if not email:
        raise HTTPException(status_code=404, detail="Email not found")

    email.is_archived = is_archived
    await db.commit()

    return {"id": email_id, "is_archived": is_archived}


ArchiveEmailId = Annotated[int, Field(gt=0, le=2_147_483_647)]


class FollowUpUpdate(BaseModel):
    follow_up: FollowUp | None


class ConditionalFollowUp(FollowUpUpdate, extra="forbid"):
    expected_version: str = Field(pattern=r"^[a-f0-9]{32}$")


class ImportantUpdate(BaseModel, extra="forbid", strict=True):
    is_important: bool


@router.patch("/{email_id}/important")
async def update_important(email_id: ArchiveEmailId, update: ImportantUpdate, db: AsyncSession = Depends(get_db)):
    email = await db.scalar(select(Email).options(load_only(Email.id, Email.is_important)).where(
        Email.id == email_id, Email.archive_trashed_at.is_(None)).with_for_update())
    if email is None:
        raise HTTPException(404, detail="Email not found")
    if email.is_important != update.is_important:
        email.is_important = update.is_important
        await db.commit()
        workspace_archive.follow_up_changed(email_id)
        mail_events.changed()
    return {"id": email_id, "is_important": update.is_important}


class FavoriteUpdate(BaseModel):
    is_favorite: bool


@router.patch("/{email_id}/favorite")
async def update_favorite(email_id: ArchiveEmailId, update: FavoriteUpdate, db: AsyncSession = Depends(get_db)):
    email = await db.scalar(select(Email).options(load_only(Email.id, Email.is_favorite)).where(
        Email.id == email_id, Email.archive_trashed_at.is_(None)).with_for_update())
    if email is None:
        raise HTTPException(404, detail="Email not found")
    if email.is_favorite != update.is_favorite:
        email.is_favorite = update.is_favorite
        await db.commit()
        workspace_archive.follow_up_changed(email_id)
        mail_events.changed()
    return {"id": email_id, "is_favorite": update.is_favorite}


@router.patch("/{email_id}/follow-up")
async def update_follow_up(email_id: ArchiveEmailId, update: FollowUpUpdate, db: AsyncSession = Depends(get_db)):
    email = await db.scalar(
        select(Email).options(load_only(Email.id, Email.follow_up))
        .where(Email.id == email_id, Email.archive_trashed_at.is_(None)).with_for_update()
    )
    if email is None:
        raise HTTPException(status_code=404, detail="Email not found")
    changed = change_flag(email, update.follow_up)
    await db.commit()
    if changed:
        workspace_archive.follow_up_changed(email_id)
        mail_events.changed()
    return {"id": email_id, "follow_up": update.follow_up}


@router.patch("/{email_id}/follow-up/conditional", dependencies=[Depends(require_owner_session)])
async def conditional_follow_up(
    email_id: ArchiveEmailId, change: ConditionalFollowUp, db: AsyncSession = Depends(get_db),
):
    """Apply one offline edit only to the status observed by the client."""
    visible = (Email.id == email_id, Email.archive_trashed_at.is_(None))
    row = (await db.execute(select(Email.id, Email.follow_up, Email.flag_version).where(*visible))).first()
    if row is None:
        raise HTTPException(404, detail="Email not found")
    if change.expected_version != task_version(row):
        raise HTTPException(409, detail={"code": "stale_follow_up"})

    values = flag_values(row.follow_up, change.follow_up)
    if not values:
        return {"id": email_id, "follow_up": row.follow_up, "follow_up_version": change.expected_version}

    # Guard the write itself, even on SQLite where FOR UPDATE does not lock.
    # Legacy rows have a NULL token, so check the corresponding status too.
    result = await db.execute(update(Email).where(
        *visible, Email.follow_up == row.follow_up, Email.flag_version == row.flag_version,
    ).values(**values).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        await db.rollback()
        if await db.scalar(select(Email.id).where(*visible)) is None:
            raise HTTPException(404, detail="Email not found")
        raise HTTPException(409, detail={"code": "stale_follow_up"})
    await db.commit()
    workspace_archive.follow_up_changed(email_id)
    mail_events.changed()
    return {"id": email_id, "follow_up": change.follow_up, "follow_up_version": values["flag_version"]}


class ArchiveSelection(BaseModel):
    email_ids: list[ArchiveEmailId] = Field(min_length=1, max_length=500)


async def set_archive_trash(db: AsyncSession, ids: list[int], *, trash: bool) -> int:
    # Validate the entire selection before changing it. Lock in stable order for
    # overlapping requests; a repeated request keeps its original trash date.
    selected = set(ids)
    rows = (await db.scalars(
        select(Email).options(load_only(Email.id, Email.archive_trashed_at))
        .where(Email.id.in_(selected)).order_by(Email.id).with_for_update()
    )).all()
    if len(rows) != len(selected):
        raise HTTPException(status_code=404, detail="Email not found")

    changed = [row for row in rows if (row.archive_trashed_at is None) == trash]
    timestamp = datetime.now(UTC) if trash else None
    for row in changed:
        row.archive_trashed_at = timestamp
    await db.commit()
    if changed:
        try:
            await workspace_archive.refresh_visibility(db)
        finally:
            mail_events.changed()
    return len(changed)


@router.post("/archive-trash")
async def trash_archive_emails(selection: ArchiveSelection, db: AsyncSession = Depends(get_db)):
    return {"updated": await set_archive_trash(db, selection.email_ids, trash=True)}


@router.post("/archive-restore")
async def restore_archive_emails(selection: ArchiveSelection, db: AsyncSession = Depends(get_db)):
    return {"updated": await set_archive_trash(db, selection.email_ids, trash=False)}


@router.delete("/{email_id}")
async def delete_email(email_id: ArchiveEmailId, db: AsyncSession = Depends(get_db)):
    """Move a single message into the recoverable archive trash."""
    await set_archive_trash(db, [email_id], trash=True)
    return {"id": email_id, "deleted": True}
