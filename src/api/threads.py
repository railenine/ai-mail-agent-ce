"""Thread management endpoints."""

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, selectinload

from src.db import get_db
from src.db.models import Thread, Email

router = APIRouter()


class ThreadResponse(BaseModel):
    id: int
    subject: Optional[str]
    participants: List[str]
    message_count: int
    first_message_at: Optional[datetime]
    last_message_at: Optional[datetime]

    class Config:
        from_attributes = True


class ThreadWithEmailsResponse(BaseModel):
    thread: ThreadResponse
    emails: List[dict]


def describe_thread(thread: Thread, visible) -> ThreadResponse:
    # The stored totals, title and participants can still include trashed mail.
    emails = sorted(visible, key=lambda message: (message.received_at, message.id))
    participants = sorted({address for email in emails for address in [email.sender, *(email.recipients or [])]})
    return ThreadResponse(
        id=thread.id, subject=emails[0].subject, participants=participants,
        message_count=len(emails), first_message_at=emails[0].received_at,
        last_message_at=emails[-1].received_at,
    )


def has_trashed_mail():
    hidden = aliased(Email)
    return select(hidden.id).where(hidden.thread_id == Thread.id, hidden.archive_trashed_at.is_not(None)).exists()


@router.get("/", response_model=List[ThreadResponse])
async def list_threads(
    db: AsyncSession = Depends(get_db),
):
    """List all email threads."""
    hidden = has_trashed_mail()
    # Existing summaries remain authoritative for unaffected threads. Only
    # partially trashed threads need to fetch their visible message metadata.
    result = await db.execute(select(Thread, Email).outerjoin(Email, and_(
        Email.thread_id == Thread.id, hidden, Email.archive_trashed_at.is_(None),
    )).where(~hidden | Email.id.is_not(None)).options(load_only(
        Email.id, Email.subject, Email.sender, Email.recipients, Email.received_at,
    )))
    descriptions = []
    partial = {}
    for thread, message in result:
        if message is None:
            descriptions.append(ThreadResponse.model_validate(thread))
        else:
            partial.setdefault(thread, []).append(message)
    descriptions.extend(describe_thread(thread, messages) for thread, messages in partial.items())
    return sorted(descriptions, key=lambda t: (t.last_message_at is not None, t.last_message_at, t.id), reverse=True)


@router.get("/{thread_id}", response_model=ThreadWithEmailsResponse)
async def get_thread(
    thread_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Get a thread with all its emails."""
    result = await db.execute(
        select(Thread, has_trashed_mail())
        .where(Thread.id == thread_id)
        .options(selectinload(Thread.emails.and_(Email.archive_trashed_at.is_(None))))
    )
    row = result.one_or_none()
    if row is None or (row[1] and not row[0].emails):
        raise HTTPException(status_code=404, detail="Thread not found")

    thread, has_hidden = row
    emails = [
        {
            "id": e.id,
            "subject": e.subject,
            "sender": e.sender,
            "body_text": (e.body_text or "")[:500],
            "received_at": e.received_at.isoformat() if e.received_at else None,
            "is_read": e.is_read,
        }
        for e in sorted(thread.emails, key=lambda x: x.received_at or "")
    ]

    return ThreadWithEmailsResponse(
        thread=describe_thread(thread, thread.emails) if has_hidden else ThreadResponse.model_validate(thread),
        emails=emails,
    )
