"""Small, read-only snapshot for selecting archive mail without loading bodies."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import require_owner_session
from src.db import Email, get_db
from src.mail.message_marks import batches

router = APIRouter(dependencies=[Depends(require_owner_session)])


@router.get("/selection")
async def selection(email_id: int = Query(gt=0, le=2_147_483_647),
                    path: str = Query(min_length=1, max_length=1024),
                    db: AsyncSession = Depends(get_db)):
    # Use exactly the reader's grouping, including custom rules and sent copies.
    snapshot = await workspace.folder_archive_for_read(db, path)
    if snapshot is None or snapshot.index is None:
        raise HTTPException(503, detail="Archive folder index is unavailable")
    index = snapshot.index
    if email_id not in index.by_folder.get(path, {}):
        raise HTTPException(404, detail="Archive message not found in folder")
    folder = workspace.find_server_folder(index.folders, path)
    ids, partial, *_ = await workspace.indexed_branch(db, index, folder, email_id)
    locations = {row.id: row for row in index.members(path, ids)}
    messages = []
    for batch in batches(locations):
        rows = await db.execute(select(
            Email.id, Email.subject, Email.sender, Email.received_at, Email.follow_up,
            Email.is_favorite, Email.is_important, func.substr(Email.body_text, 1, 180).label("preview"),
        ).where(Email.id.in_(batch), Email.archive_trashed_at.is_(None)))
        for row in rows:
            location = locations[row.id]
            messages.append(dict(
                archive_id=row.id, folder=location.folder, unread=not location.is_read,
                sender=row.sender, subject=row.subject, preview=" ".join((row.preview or "").split()),
                received_at=index.sent_dates.get(row.id) or row.received_at,
                follow_up=row.follow_up, is_favorite=row.is_favorite, is_important=row.is_important,
            ))
    if len(messages) != len(locations):
        raise HTTPException(409, detail="Mail changed while selecting")
    return {"messages": messages, "partial": partial}
