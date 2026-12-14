"""Owner operations on archive folders and independently managed physical IMAP mailboxes."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace, workspace_move
from src.api.compose import require_owner_session
from src.config import settings
from src.db import get_db
from src.db.archive_models import PhysicalArchiveFolder
from src.mail.archive_workspace import workspace_archive
from src.mail.events import mail_events
from src.mail.imap_client import IMAPReaderMetadataUnavailable
from src.mail.physical_folders import FolderProblem, archive_folders, children_allowed, component, folder_named, local_folders, new_path

Source = Literal["archive", "imap"]
router = APIRouter(route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])


class PhysicalFolderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Source
    name: str = Field(min_length=1, max_length=255)
    parent: str | None = Field(default=None, min_length=1, max_length=1024)


def fail(problem):
    return HTTPException(problem.status, detail={"code": problem.code})


@router.get("/physical-folders")
async def list_physical_folders(source: Source, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    if source == "archive":
        folders = await archive_folders(db, workspace_archive.current(db))
        conflicts = {f.path for f in folders if f.folder_conflict}
    else:
        if not settings.imap_enabled:
            raise fail(FolderProblem("imap_unavailable", 503))
        try:
            async with workspace.imap_session() as client:
                _, folders = await client.list_reader_folders(discover_move=False)
        except IMAPReaderMetadataUnavailable as exc:
            raise fail(FolderProblem("imap_unavailable", 503)) from exc
        conflicts = {f.path for f in await local_folders(db)}
    return {"source": source, "folders": [
        {"path": f.path, "delimiter": f.delimiter, "selectable": f.selectable, "folder_conflict": f.path in conflicts,
         "can_have_children": f.path not in conflicts and (source == "archive" or children_allowed(f))}
        for f in sorted(folders, key=lambda x:x.path)
    ]}


async def create_archive(db, change):
    folders = await archive_folders(db, workspace_archive.current(db))
    parent = folder_named(folders, change.parent) if change.parent is not None else None
    if change.parent is not None and parent is None:
        raise FolderProblem("parent_not_found", 404)
    if parent and parent.folder_conflict:
        raise FolderProblem("folder_name_conflict")
    delimiter = parent.delimiter if parent and parent.delimiter else "/"
    path = new_path(change.name, parent.path if parent else None, delimiter)
    existing = await db.get(PhysicalArchiveFolder, path)
    if existing is not None:
        if existing.folder_conflict:
            raise FolderProblem("folder_name_conflict")
        return existing, False
    if folder_named([*folders, *workspace_archive.pending_imap_folders(db)], path) or path.upper() == "INBOX":
        raise FolderProblem("folder_name_conflict")
    new = PhysicalArchiveFolder(path=path, delimiter=delimiter)
    db.add(new)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.get(PhysicalArchiveFolder, path)
        if existing is None:
            raise
        return existing, False
    await workspace_archive.refresh_visibility(db)
    return new, True


@router.post("/physical-folders")
async def create_physical_folder(change: PhysicalFolderCreate, request: Request,
                                 db: AsyncSession = Depends(get_db)):
    try:
        component(change.name, None)
        async with workspace_move.archive_move_slot():
            if change.source == "archive":
                folder, created = await create_archive(db, change)
            else:
                if not settings.imap_enabled:
                    raise FolderProblem("imap_unavailable", 503)
                blocked = {f.path for f in await local_folders(db)}
                async with workspace.imap_session() as client:
                    folder, created = await client.create_listed_folder(change.name, change.parent, blocked)
                workspace_archive.remember_imap_creation(db, folder)
                wake = getattr(request.app.state, "archive_wakeup", None)
                if wake:
                    wake.set()
    except IMAPReaderMetadataUnavailable as exc:
        raise fail(FolderProblem("imap_unavailable", 503)) from exc
    except FolderProblem as exc:
        raise fail(exc) from exc
    if created:
        mail_events.changed()
    return {"source": change.source, "path": folder.path, "delimiter": folder.delimiter, "created": created}
