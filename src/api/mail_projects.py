"""Private projects link archive originals. No IMAP write or folder mutation."""
import asyncio
from collections import defaultdict
from datetime import timezone
import hashlib
import json
import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import agent_folders, personal, recipient_suggestions, workspace
from src.api.compose import Input, require_owner_session
from src.api.mail_settings import private
from src.api.search_conditions import Term
from src.db import ArchivedFolderMembership, Email, EmailReaderHeaders, get_db
from src.mail import archive_threads, project_store
from src.mail.archive_workspace import message_read_locations
from src.mail.message_marks import batches
from src.mail.owner_work_profile import Label

router = APIRouter(prefix="/projects", route_class=workspace.MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])

PAGE = 25
MAX_LINKS = 128
MAX_MESSAGES = 5000  # Same limit as the file library's archive_ids.


class Detail(Input):
    id: personal.Key


class Search(Input):
    q: Term = ""
    offset: int = Field(default=0, ge=0, le=2_147_483_647)


class Save(Input):
    id: personal.Key | None = None
    version: personal.Number | None = None
    name: Label | None = None
    add: personal.Number | None = None
    remove: personal.Number | None = None
    folder_path: workspace.MoveFolderPath | None = None
    agent_folder_id: personal.Number | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if (self.id is None) != (self.version is None):
            raise ValueError("Missing version")
        if self.id is None:
            if self.name is None or self.remove is not None:
                raise ValueError("Expected a new project")
        elif sum(v is not None for v in (self.name, self.add, self.remove)) != 1:
            raise ValueError("Expected one action")
        if self.agent_folder_id and self.folder_path is not None:
            raise ValueError("Choose only one grouping scope")
        if (self.folder_path is not None or self.agent_folder_id) and not self.add:
            raise ValueError("Unexpected folder")
        return self


async def _store(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except project_store.Conflict:
        raise HTTPException(409, "Проект изменился. Обновите список.") from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Проекты временно недоступны.") from None


async def _load(key):
    project = await _store(project_store.read, key)
    if not project:
        raise HTTPException(404, "Проект не найден.")
    return project


def _stamp(value):
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


async def _locations(db, ids):
    result = {}
    for batch in batches(ids):
        preferred, _ = await message_read_locations(db, batch)
        result.update({k: row.folder or "" for k, row in preferred.items()})
    return result


async def _linked(db, anchors=None, term=""):
    """Same evidence and grouping as archive/linked-thread, once per mode per request."""
    stored = select(
        Email.id, Email.subject, Email.sender, Email.received_at, Email.message_id, Email.imap_identifiers,
    ).where(Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None)).subquery()
    try:
        data = await archive_threads._headers(db, stored.c)
    except archive_threads.ArchiveIndexLimit:
        raise HTTPException(503, "Превышен размер индекса переписок.") from None
    search = anchors is None
    if search:
        anchors = {h.uid for h in data[0] if term in h.subject.casefold() or term in h.sender.casefold()}
    if not anchors:
        return [] if search else {}
    paths = defaultdict(list)
    member = ArchivedFolderMembership
    stmt = select(member.email_id, member.folder)
    if len(anchors) <= 500:
        stmt = stmt.where(member.email_id.in_(anchors))
    for uid, path in await db.execute(stmt):
        if uid in anchors:
            paths[uid].append(path)

    def group():
        modes = {uid: archive_threads.cargo_mode(paths[uid]) for uid in anchors}
        by_anchor = {}
        for cargo in set(modes.values()):
            for members, partial in archive_threads.archive_groups(*data, cargo):
                included = [h.uid for h in members if modes.get(h.uid) == cargo]
                if not included:
                    continue
                members.sort(key=lambda h: (h.received_at, h.uid), reverse=True)
                if search:
                    hit = next(h for h in members if modes.get(h.uid) == cargo)
                    by_anchor[hit.uid] = (hit, len(members))
                    continue
                entry = ([h.uid for h in members], partial)
                for uid in included:
                    by_anchor[uid] = entry
        if search:
            return sorted(by_anchor.values(), key=lambda pair: (pair[0].received_at, pair[0].uid), reverse=True)
        return by_anchor

    return await asyncio.to_thread(group)


async def _resolve(db, links):
    anchors = await personal.originals(db, {link["id"] for link in links})
    current = [link for link in links if anchors.get(link["id"], (None,))[0] == link["signature"]]
    linked = {link["id"] for link in current if not link["folder_path"] and not link.get("agent_folder_id")}
    virtual = {}
    global_groups = await _linked(db, linked) if linked else {}
    result = {}
    for link in current:
        path, uid = link["folder_path"], link["id"]
        if _identity(link) in result:
            continue
        agent = link.get("agent_folder_id")
        if agent:
            if agent not in virtual:
                try:
                    folder = await agent_folders.find_folder(db, agent)
                    config = await agent_folders.grouping.setting(db, agent_id=agent)
                    view, _ = await agent_folders.agent_view(db, folder, config)
                    virtual[agent] = view.by_id
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    virtual[agent] = {}
            branch = virtual[agent].get(uid)
            if branch and uid in branch.ids:
                result[_identity(link)] = (list(branch.ids), False)
            continue
        if not path:
            if uid in global_groups:
                result[_identity(link)] = global_groups[uid]
            continue
        try:
            snapshot = await workspace.folder_archive_for_read(db, path)
            if snapshot is None or snapshot.index is None:
                continue
            index = snapshot.index
            folder = workspace.find_server_folder(index.folders, path)
            if uid not in index.by_folder.get(path, {}):
                continue
            ids, partial, *_ = await workspace.indexed_branch(db, index, folder, uid)
            result[_identity(link)] = (sorted(ids, key=lambda i: (index.title_headers[i].received_at, i), reverse=True), partial)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            # A missing folder must not fall back to a different grouping rule.
    return result


def _identity(link):
    return link["id"], (link["folder_path"], link.get("agent_folder_id")), link["signature"]


async def _project_groups(db, links):
    resolved = await _resolve(db, links)
    return {uid: entry for (uid, _, _), entry in resolved.items()}


@router.get("")
async def list_projects():
    return {"items": await _store(project_store.all_projects)}


@router.post("/search")
async def search(query: Search, db: AsyncSession = Depends(get_db)):
    hits = await _linked(db, term=query.q.strip().casefold())
    page = hits[query.offset:query.offset + PAGE]
    locations = await _locations(db, [h.uid for h, _ in page])
    return {"items": [dict(id=h.uid, subject=h.subject, sender=h.sender, date=_stamp(h.received_at),
                           folder=locations.get(h.uid, ""), count=count) for h, count in page if h.uid in locations],
            "more": query.offset + PAGE < len(hits)}


@router.post("/save")
async def save(body: Save, db: AsyncSession = Depends(get_db)):
    project = await _load(body.id) if body.id else {"links": [], "name": "", "version": None}
    if project["version"] != body.version:
        raise HTTPException(409, "Проект изменился. Обновите список.")
    links = project["links"]
    if body.add:
        if len(links) >= MAX_LINKS:
            raise HTTPException(422, "В проекте уже 128 переписок.")
        if any(link["id"] == body.add for link in links):
            raise HTTPException(409, "Переписка уже добавлена.")
        sources = await personal.originals(db, [body.add], writing=True)
        if not sources:
            raise HTTPException(404, "Письмо недоступно в архиве.")
        added = dict(id=body.add, folder_path=body.folder_path, agent_folder_id=body.agent_folder_id,
                     signature=sources[body.add][0])
        groups = await _project_groups(db, [*links, added])
        if body.add not in groups:
            raise HTTPException(404, "Ветка недоступна в этой папке.")
        new_ids = set(groups.pop(body.add)[0])
        if any(new_ids == set(ids) for ids, _ in groups.values()):
            raise HTTPException(409, "Переписка уже добавлена.")
        links.append(added)
    if body.remove:
        links = [link for link in links if link["id"] != body.remove]
        if len(links) == len(project["links"]):
            raise HTTPException(404, "Ветки нет в проекте.")
    return await _store(project_store.write, body.id, body.version, body.name or project["name"], links)


async def project_detail(db, key):
    project = await _load(key)
    links = project.pop("links")
    groups = await _project_groups(db, links)
    # Reserve room for every verified source even in a project with an oversized branch.
    chosen = dict.fromkeys(groups)
    partial = len(groups) != len(links)
    for ids, incomplete in groups.values():
        partial |= incomplete
        for uid in ids:
            if uid in chosen:
                continue
            if len(chosen) == MAX_MESSAGES:
                partial = True
                break
            chosen[uid] = None
    sources = await personal.originals(db, chosen)
    contacts, messages = {}, {}
    for batch in batches(sources):
        rows = (await db.execute(select(
            Email.id, Email.sender, Email.recipients, EmailReaderHeaders.to_addresses, EmailReaderHeaders.cc_addresses,
            Email.received_at, Email.follow_up,
            func.substr(func.coalesce(EmailReaderHeaders.subject, Email.subject, ""), 1, 1000).label("subject"),
        ).outerjoin(EmailReaderHeaders, EmailReaderHeaders.email_id == Email.id).where(
            Email.id.in_(batch), Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None)))).all()
        messages.update({row.id: row for row in rows})
        await asyncio.to_thread(recipient_suggestions.collect,
                                [(r.sender, r.recipients, r.to_addresses, r.cc_addresses) for r in rows], contacts)
    if len(messages) != len(chosen) or any(
        link["id"] in groups and sources[link["id"]][0] != link["signature"] for link in links
    ):
        raise HTTPException(409, "Письма изменились. Обновите проект.")
    locations = await _locations(db, messages)
    threads, tasks = [], []
    for link in links:
        uid = link["id"]
        anchor = messages.get(uid) if uid in groups else None
        members = [i for i in groups[uid][0] if i in messages] if anchor else []
        threads.append(dict(id=uid, subject=anchor.subject if anchor else "", sender=anchor.sender if anchor else "",
                            date=_stamp(anchor.received_at) if anchor else None,
                            folder=locations.get(uid, "") if anchor else "", folder_path=link["folder_path"],
                            agent_folder_id=link.get("agent_folder_id"), unavailable=not anchor, ids=members))
    ordered = sorted(messages.values(), key=lambda r: (r.received_at, r.id), reverse=True)
    for row in ordered:
        if row.follow_up:
            tasks.append(dict(id=row.id, subject=row.subject or "", sender=row.sender,
                              date=_stamp(row.received_at), folder=locations.get(row.id, ""), status=row.follow_up))
    participants = [dict(name=name, email=email) for name, email, _ in sorted(
        contacts.values(), key=lambda c: (-c[2], c[1].casefold()))]
    state = [project, [thread["ids"] for thread in threads], sorted((i, s[0]) for i, s in sources.items())]
    return dict(**project, revision=hashlib.sha256(json.dumps(state).encode()).hexdigest(),
                threads=threads, participants=participants, tasks=tasks, partial=partial, ids=[r.id for r in ordered])


@router.post("/detail")
async def detail(body: Detail, db: AsyncSession = Depends(get_db)):
    return await project_detail(db, body.id)


class Related(Input):
    ids: list[personal.Number] = Field(max_length=MAX_MESSAGES)


@router.post("/related")
async def related(body: Related, db: AsyncSession = Depends(get_db)):
    wanted = set(body.ids)
    if not wanted:
        return {"items": []}
    projects = await _store(project_store.linked_projects)
    groups = await _resolve(db, [link for p in projects for link in p["links"]])
    matching = {k for k, (ids, _) in groups.items() if not wanted.isdisjoint(ids)}
    return {"items": [dict(id=p["id"], name=p["name"]) for p in projects
                      if any(_identity(link) in matching for link in p["links"])]}
