"""Owner settings and non-mutating previews for conversation grouping."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import agent_folders, workspace
from src.api.compose import require_owner_session
from src.db import get_db
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, FolderThreadSetting, PhysicalArchiveFolder
from src.config import settings
from src.mail.events import mail_events
from src.mail import conditional_threads as grouping
from src.mail.archive_workspace import workspace_archive

router = APIRouter(prefix="/folder-threading", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
PathParam = Annotated[str | None, Query(min_length=1, max_length=1024)]
AgentParam = Annotated[int | None, Query(gt=0, le=2_147_483_647)]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    match: Literal["all", "any"]
    filters: list[agent_folders.Rule] = Field(min_length=1, max_length=8)
    whole_thread: bool = False


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["normal", "separate", "rules"]
    rules: list[Rule] = Field(default_factory=list, max_length=12)
    revision: int = Field(default=0, ge=0, le=2_147_483_647)

    @model_validator(mode="after")
    def valid_order(self):
        if self.mode == "rules" and not self.rules:
            raise ValueError("Missing rules")
        if len({r.name.casefold() for r in self.rules}) != len(self.rules):
            raise ValueError("Duplicate rule name")
        return self


class Save(Config):
    revision: int = Field(ge=0, le=2_147_483_646)


async def target(db, path, agent_folder_id):
    if (path is None) == (agent_folder_id is None) or path and any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise HTTPException(422, detail={"code": "invalid_folder"})
    if agent_folder_id:
        return await agent_folders.find_folder(db, agent_folder_id)
    snapshot = workspace_archive.current(db)
    catalog = [*(snapshot.folders if snapshot else ()), *workspace_archive.pending_imap_folders(db)]
    known_imap = any(f.path == path and f.selectable for f in catalog)
    local = await db.get(PhysicalArchiveFolder, path)
    live = select(EmailMailbox.id).where(EmailMailbox.folder == path).exists()
    if local and (local.folder_conflict or known_imap or await db.scalar(select(live))):
        raise HTTPException(409, detail={"code":"ambiguous_folder"})
    retained = select(ArchivedFolderMembership.email_id).where(ArchivedFolderMembership.folder == path).exists()
    if local or known_imap or await db.scalar(select(or_(live, retained))):
        return None
    if settings.imap_enabled:
        # A new empty external IMAP folder may not yet be covered by the worker.
        async with workspace.imap_session() as client:
            folders = await client.list_folders()
        if any(f.path == path and f.selectable for f in folders):
            return None
    raise HTTPException(404, detail={"code":"folder_not_found"})


def present(current, folder):
    return {"mode": current.mode if current else "separate" if folder and folder.flatten_threads else "normal",
            "rules": current.rules if current else [], "revision": current.revision if current else 0,
            "applies_to": "archive"}


@router.get("")
async def read_config(path: PathParam = None, agent_folder_id: AgentParam = None, db: AsyncSession = Depends(get_db)):
    folder = await target(db, path, agent_folder_id)
    return present(await grouping.setting(db, path=path, agent_id=agent_folder_id), folder)


@router.put("")
async def save_config(data: Save, path: PathParam = None, agent_folder_id: AgentParam = None,
                      db: AsyncSession = Depends(get_db)):
    await target(db, path, agent_folder_id)
    key = grouping.setting_key(path, agent_folder_id)
    values = dict(mode=data.mode, rules=[r.model_dump(exclude_defaults=True) for r in data.rules], revision=data.revision + 1)
    if data.revision:
        result = await db.execute(update(FolderThreadSetting).where(FolderThreadSetting.scope_key == key,
                                  FolderThreadSetting.revision == data.revision).values(**values))
        if result.rowcount != 1:
            raise HTTPException(409, detail={"code": "grouping_changed"})
    else:
        db.add(FolderThreadSetting(scope_key=key, path=path, agent_folder_id=agent_folder_id, **values))
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, detail={"code": "grouping_changed"}) from exc
    mail_events.changed()
    return {**values, "applies_to": "archive"}


@router.post("/preview")
async def preview(data: Config, path: PathParam = None, agent_folder_id: AgentParam = None,
                  db: AsyncSession = Depends(get_db)):
    folder = await target(db, path, agent_folder_id)
    config = FolderThreadSetting(mode=data.mode, rules=[r.model_dump(exclude_defaults=True) for r in data.rules], revision=data.revision)
    branches = []
    rows = {}
    unreadable_html = 0
    if folder:
        view, rows = await agent_folders.agent_view(db, folder, config)
        branches = view.ordered
        unreadable_html = view.unreadable_html
    else:
        snapshot = await workspace_archive.for_read(db, allow_cold=True)
        if snapshot and snapshot.index is None:
            raise HTTPException(503, detail={"code": "archive_index_unavailable"})
        index = snapshot.index if snapshot else None
        physical = next((f for f in index.folders if f.path == path and f.selectable), None) if index else None
        if physical:
            view = await grouping.physical_view(db, index, physical, config, preview=True)
            branches, unreadable_html = view.ordered, view.unreadable_html
            rows = index.by_folder.get(path, {})
    counts = {branch.name:len(branch.ids) for branch in branches if branch.name}
    return {"thread_count":len(branches), "total_messages":sum(len(b.ids) for b in branches), "unreadable_html":unreadable_html,
            "groups":[{"name":r.name, "messages":counts.get(r.name, 0), "threads":int(r.name in counts)}
                      for r in data.rules if data.mode == "rules" or r.whole_thread],
            "samples":[{"subject":b.name or rows[b.anchor].subject or "(Без темы)", "message_count":len(b.ids)}
                       for b in branches[:6]]}
