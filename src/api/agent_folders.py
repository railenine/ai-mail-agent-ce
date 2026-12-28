"""Saved folders of the agent: filters over the local archive. Nothing is moved or changed."""

import hashlib
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.workspace import archived_messages, group_archive
from src.mail.thread_titles import stored_title_header, thread_subject
from src.mail.message_marks import load_marks
from src.mail.attachment_indicators import attachment_ids, attachment_messages
from src.db import get_db
from src.db.archive_models import AgentFolder
from src.mail.archive_workspace import archived_read_state, message_read_locations
from src.db.models import Email
from src.mail.agent_folders import FIELDS, OPERATORS, folder_matches
from src.mail import conditional_threads as grouping

router = APIRouter(prefix="/agent-folders")
PAGE = 50


class Rule(BaseModel):
    field: str
    operator: str
    value: str = Field(min_length=1, max_length=200)

    @field_validator("field")
    @classmethod
    def known_field(cls, value):
        if value not in FIELDS:
            raise ValueError("unknown field")
        return value

    @field_validator("operator")
    @classmethod
    def known_operator(cls, value):
        if value not in OPERATORS:
            raise ValueError("unknown operator")
        return value

    @field_validator("value")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("empty value")
        return value.strip()


class Filter(BaseModel):
    match: Literal["all", "any"] = "any"
    filters: list[Rule] = Field(min_length=1, max_length=10)


class FolderIn(Filter):
    name: str = Field(min_length=1, max_length=100)
    create_in_imap: bool = False
    parent_id: int | None = None
    flatten_threads: bool = False

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("empty name")
        return value


class FolderOut(BaseModel):
    id: int
    name: str
    match: str
    filters: list[Rule]
    create_in_imap: bool
    parent_id: int | None
    flatten_threads: bool


class Preview(BaseModel):
    messages: int
    threads: int


def reject_imap_create(data: FolderIn):
    if data.create_in_imap:
        raise HTTPException(status_code=501, detail="Creating IMAP folders is not enabled yet")


async def find_folder(db, folder_id: int) -> AgentFolder:
    folder = await db.get(AgentFolder, folder_id)
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    return folder


async def check_parent_cycle(db, folder_id: int | None, parent_id: int | None) -> None:
    """Ensure parent_id does not create a cycle."""
    if not parent_id:
        return
    if folder_id == parent_id:
        raise HTTPException(status_code=400, detail="Folder cannot be its own parent")
    # Walk up the parent chain to detect cycles
    visited = {folder_id} if folder_id else set()
    current = parent_id
    while current:
        if current in visited:
            raise HTTPException(status_code=400, detail="Parent cycle detected")
        visited.add(current)
        parent = await db.get(AgentFolder, current)
        if not parent:
            raise HTTPException(status_code=404, detail="Parent folder not found")
        current = parent.parent_id


async def groups_for(db, match: str, rules: list[dict]):
    """Archive-wide branches that contain at least one message matching the filter.
    
    Returns full threads; filtering messages within threads is done later when viewing."""
    needs_body = any(rule["field"] == "text" for rule in rules)
    columns = [Email.id, Email.sender, Email.recipients, Email.subject]
    if needs_body:
        columns.append(Email.body_text)
    candidates = await db.stream(select(*columns).where(Email.archive_trashed_at.is_(None))
                                 .execution_options(yield_per=32))
    matched = set()
    try:
        async for row in candidates:
            if folder_matches(row, match, rules):
                matched.add(row.id)
    finally:
        await candidates.close()
    if not matched:
        return [], matched
    rows = (await db.execute(select(
        Email.id, Email.subject, Email.sender, Email.received_at, archived_read_state().label("is_read"),
        Email.message_id, Email.imap_identifiers, Email.follow_up, Email.flag_version, Email.is_favorite, Email.is_important,
    ).where(Email.archive_trashed_at.is_(None)))).all()
    by_email = {row.id: row for row in rows}
    matched.intersection_update(by_email)
    anchors = {email_id: by_email[email_id] for email_id in matched}
    groups = group_archive(by_email, anchors, anchor_key=lambda row: (row.received_at, row.id))
    
    # Ensure every matched email appears in at least one group (as a single-message thread if orphaned)
    emails_in_groups = {email.id for _, members in groups for email in members}
    orphaned = matched - emails_in_groups
    for email_id in orphaned:
        email = by_email[email_id]
        groups.append((email, [email]))
    
    # Re-sort after adding orphaned emails
    groups.sort(key=lambda group: (group[0].received_at, group[0].id), reverse=True)
    return groups, matched


@router.get("", response_model=list[FolderOut])
async def list_folders(db: AsyncSession = Depends(get_db)):
    return (await db.scalars(select(AgentFolder).order_by(AgentFolder.name))).all()


@router.post("", response_model=FolderOut, status_code=201)
async def create_folder(data: FolderIn, db: AsyncSession = Depends(get_db)):
    reject_imap_create(data)
    await check_parent_cycle(db, None, data.parent_id)
    folder = AgentFolder(name=data.name, match=data.match, create_in_imap=False,
                         parent_id=data.parent_id, flatten_threads=data.flatten_threads,
                         filters=[rule.model_dump() for rule in data.filters])
    db.add(folder)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A folder with this name already exists") from exc
    return folder


@router.put("/{folder_id}", response_model=FolderOut)
async def update_folder(folder_id: int, data: FolderIn, db: AsyncSession = Depends(get_db)):
    reject_imap_create(data)
    folder = await find_folder(db, folder_id)
    await check_parent_cycle(db, folder_id, data.parent_id)
    folder.name, folder.match = data.name, data.match
    folder.parent_id = data.parent_id
    folder.flatten_threads = data.flatten_threads
    folder.filters = [rule.model_dump() for rule in data.filters]
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="A folder with this name already exists") from exc
    return folder


@router.delete("/{folder_id}", status_code=204)
async def delete_folder(folder_id: int, db: AsyncSession = Depends(get_db)):
    await db.delete(await find_folder(db, folder_id))
    await db.commit()


@router.post("/preview", response_model=Preview)
async def preview(data: Filter, db: AsyncSession = Depends(get_db)):
    groups, matched = await groups_for(db, data.match, [rule.model_dump() for rule in data.filters])
    return Preview(messages=len(matched), threads=len(groups))


def follow_up_revision(members):
    flags = sorted((row.id, row.follow_up, getattr(row, "flag_version", None), row.is_favorite, row.is_important)
                   for row in members if row.follow_up or row.is_favorite or row.is_important)
    if not flags:
        return ""
    return hashlib.blake2b(json.dumps(flags).encode(), digest_size=16).hexdigest()


def branch_revision(config, members):
    if not config:
        return follow_up_revision(members)
    identities = sorted((r.id, r.is_read, r.follow_up, getattr(r, "flag_version", None),
                         r.is_favorite, r.is_important) for r in members)
    return hashlib.blake2b(json.dumps([config.revision, identities]).encode(), digest_size=16).hexdigest()


@router.get("/{folder_id}/threads")
async def folder_threads(folder_id: int, offset: int = Query(0, ge=0), limit: int = Query(PAGE, ge=1, le=500),
                         db: AsyncSession = Depends(get_db), favorites_only: bool = False,
                         important_only: bool = False, request: Request = None):
    folder = await find_folder(db, folder_id)
    config = await grouping.setting(db, agent_id=folder_id)
    view, rows = await agent_view(db, folder, config)
    marks = await load_marks(db, owner=request is not None and getattr(request.state, "panel_cookie_authenticated", False))
    branches = [b for b in view.ordered if (not favorites_only or any(rows[i].is_favorite for i in b.ids))
                and (not important_only or any(rows[i].is_important for i in b.ids))]
    page = branches[offset:offset + limit]
    files = await attachment_ids(db, (i for branch in page for i in branch.ids))
    return {
        "total": len(branches), "has_more": offset + len(page) < len(branches), "grouping_applied": True,
        "threads": [{
            **marks.summary(branch.ids),
            "attachment_messages": attachment_messages(members, files),
            "anchor_id": anchor.id, "subject": branch.name or anchor.subject or "(Без темы)", "sender": anchor.sender,
            "received_at": anchor.received_at, "unread": any(not row.is_read for row in members),
            "message_count": len(members),
            "follow_up_revision": branch_revision(config, members),
            "search_text": " ".join(f"{row.subject} {row.sender}" for row in members),
        } for branch in page for anchor, members in [(rows[branch.anchor], [rows[i] for i in branch.ids])]],
    }


async def agent_view(db, folder, config=None):
    groups, matched = await groups_for(db, folder.match, folder.filters)
    rows = {r.id:r for _, members in groups for r in members}
    # Keep the membership of the saved view, independently of its new presentation.
    if folder.flatten_threads:
        rows = {i:r for i, r in rows.items() if i in matched}
    ordinary = {}
    branches = []
    for anchor, members in groups:
        ids = tuple(r.id for r in members if r.id in rows)
        if ids:
            ordinary.update(dict.fromkeys(ids, ids))
            branches.append(grouping.Branch(anchor.id, ids, None))
    mode = config.mode if config else ("separate" if folder.flatten_threads else "normal")
    if mode == "normal" and not grouping.has_custom_view(config):
        return grouping.Branches(branches), rows
    return await grouping.partitions(db, mode, config.rules if config else [], ordinary, rows, rows), rows


async def agent_branch(folder_id, anchor_id, db):
    folder = await find_folder(db, folder_id)
    config = await grouping.setting(db, agent_id=folder_id)
    view, rows = await agent_view(db, folder, config)
    branch = view.by_id.get(anchor_id)
    if branch is None:
        raise HTTPException(404, detail="Thread not found in this folder")
    return branch, rows, config


async def folder_thread_members(folder_id: int, anchor_id: int, db: AsyncSession):
    branch, rows, _ = await agent_branch(folder_id, anchor_id, db)
    return [rows[i] for i in branch.ids]


@router.get("/{folder_id}/threads/{anchor_id}/messages")
async def folder_thread_messages(folder_id: int, anchor_id: int, db: AsyncSession = Depends(get_db),
                                 cursor: str | None = None, order: grouping.PageOrder = "newest"):
    branch, rows, config = await agent_branch(folder_id, anchor_id, db)
    ids, after = branch.ids, None
    if branch.name:
        try:
            ordered = sorted(ids, key=lambda i: grouping.date_key(rows[i].received_at, i))
            ids, after = grouping.detail_page(ordered, anchor_id, cursor, config.revision, folder_id, order)
        except grouping.ChangedPage:
            raise HTTPException(409, detail={"code":"grouping_changed"})
    elif cursor:
        raise HTTPException(409, detail={"code":"grouping_changed"})
    locations, aliases = await message_read_locations(db, ids)
    messages = await archived_messages(db, locations, aliases=aliases)
    return {
        "messages": grouping.page_messages(messages, ids) if branch.name else messages,
        "partial": False,
        "thread_subject": branch.name or thread_subject(stored_title_header(rows[i]) for i in branch.ids),
        "next_cursor": after, "message_count": len(branch.ids), "page_order": order if branch.name else None,
    }
