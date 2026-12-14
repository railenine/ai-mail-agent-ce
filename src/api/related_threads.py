"""Preview a Hermes grouping rule against the archive and confirm that exact result."""
import time
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import archive_assist, folder_threading, workspace
from src.api.archive_assist import ArchiveId
from src.api.compose import require_owner_session
from src.api.workspace_move import archive_move_slot
from src.db import Email, get_db
from src.db.archive_models import FolderThreadSetting
from src.mail import conditional_threads as grouping, related_search
from src.mail.archive_workspace import ArchiveIndex, archive_read_locations
from src.mail.folders import MailboxFolder
from src.mail.message_marks import owner_key
from src.mail.preview_signature import digest, sign, unpack

router = APIRouter(route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
MAX_PREVIEW = 300
PURPOSE = b"related-preview-v1:"


class Context(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    thread_anchor: ArchiveId | None = None
    agent_folder_id: ArchiveId | None = None


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024)
    rule: folder_threading.Rule
    token: str = Field(min_length=1, max_length=12288)


def stale():
    return HTTPException(409, detail="Предпросмотр устарел. Повторите поиск связанных веток.")


def verified_claims(email_id, data):
    try:
        claims = unpack(PURPOSE, data.token)
        if (time.time() >= claims["expires"] or claims["owner"] != owner_key() or
                claims["id"] != email_id or claims["path"] != data.path or
                claims["rule"] != digest(data.rule.model_dump())):
            raise ValueError
        return claims
    except (ValueError, KeyError, TypeError):
        raise stale() from None


@dataclass
class Scope:
    index: ArchiveIndex
    folder: MailboxFolder
    current: list[int]
    config: dict
    active_rule: dict | None
    previous_view: grouping.Branches | None


async def check_index(db, index):
    # A failed or partial IMAP scan may commit rows before publishing its new index.
    # Compare visible locations, ignoring flags and duplicate UIDs of the same original.
    locations = archive_read_locations()
    query = select(Email.id, locations.c.folder).outerjoin(locations, locations.c.email_id == Email.id).where(
        Email.archive_trashed_at.is_(None), or_(locations.c.email_id.is_not(None), Email.raw_archive_path.is_not(None))
    ).distinct()
    expected = {(uid, row.folder) for uid, rows in index.locations.items() for row in rows}
    stream = await db.stream(query.execution_options(yield_per=512))
    try:
        async for pair in stream:
            if tuple(pair) not in expected:
                raise stale()
            expected.remove(tuple(pair))
    finally:
        await stream.close()
    if expected:
        raise stale()


async def scope(db, email_id, context):
    snapshot = await workspace.workspace_archive.for_read(db, allow_cold=True)
    if not snapshot or snapshot.index is None:
        raise HTTPException(503, detail="Полный индекс архива пока недоступен.")
    index = snapshot.index
    await check_index(db, index)
    anchor = context.thread_anchor or email_id
    if email_id not in index.locations or anchor not in index.locations:
        raise HTTPException(404, detail="Исходное письмо больше не доступно в архиве.")
    if context.path and context.agent_folder_id:
        raise HTTPException(422, detail="Выберите одну исходную папку.")
    if context.path:
        folder = workspace.find_server_folder(index.folders, context.path)
        if anchor not in index.by_folder.get(folder.path, {}):
            raise stale()
        ids, *_ = await workspace.indexed_branch(db, index, folder, anchor)
    else:
        action = archive_assist.Assistance(action="summary", thread_anchor=anchor, agent_folder_id=context.agent_folder_id)
        ids, _ = await archive_assist.member_ids(db, email_id, action)
        folders = {f.path: f for f in index.folders if f.selectable and not f.folder_conflict}
        folder = None
        for uid in dict.fromkeys([anchor, email_id, *ids]):
            paths = [r.folder for r in index.locations.get(uid, ()) if r.folder in folders]
            if paths:
                folder = folders[min(paths, key=lambda p: (p.upper() != "INBOX", p))]
                break
        if folder is None:
            raise HTTPException(409, detail="У исходной переписки нет папки для сохранения правила.")
    if folder.folder_conflict or email_id not in ids or not all(i in index.locations for i in ids):
        raise stale()
    existing = await grouping.setting(db, path=folder.path)
    view = await grouping.physical_view(db, index, folder, existing)
    branch = view.by_id.get(email_id) if view else None
    active = next((r for r in existing.rules if r.get("whole_thread") and r["name"] == branch.name), None) if branch else None
    return Scope(index, folder, sorted(ids), folder_threading.present(existing, None), active, view)


def proposed_rule(raw, target):
    rule = folder_threading.Rule.model_validate({**raw, "whole_thread": True})
    old = target.active_rule
    # Keep both the old and new criteria if their union fits the folder editor.
    if (old and (old["match"] == "any" or len(old["filters"]) == 1)
            and (rule.match == "any" or len(rule.filters) == 1)):
        conditions = list(old["filters"])
        for condition in rule.filters:
            if condition.model_dump() not in conditions:
                conditions.append(condition.model_dump())
        if len(conditions) <= 8:
            return folder_threading.Rule(name=old["name"], match="any", filters=conditions, whole_thread=True)
    names = {r["name"].casefold() for r in target.config["rules"]}
    original = rule.name
    suffix = 2
    while rule.name.casefold() in names:
        tail = f" ({suffix})"
        rule.name = original[:80-len(tail)] + tail
        suffix += 1
    return rule


def planned_rules(target, rule):
    rules = list(target.config["rules"])
    updated = rule.model_dump(exclude_defaults=True)
    if target.active_rule:
        pos = rules.index(target.active_rule)
        if target.active_rule["name"] == rule.name:
            rules[pos] = updated
        else:
            # Keep the older predicate for future mail, even for complex AND rules.
            rules.insert(pos, updated)
    else:
        rules.append(updated)
    return rules


async def projection(db, target, email_id, rule):
    config = FolderThreadSetting(mode=target.config["mode"], revision=target.config["revision"],
                                rules=planned_rules(target, rule))
    view = await grouping.physical_view(db, target.index, target.folder, config, preview=True)
    branch = view.by_id.get(email_id)
    if not branch or branch.name != rule.name or not set(target.current).issubset(branch.ids):
        return None, []
    if target.active_rule:
        previous = target.previous_view.by_id
        if not set(previous[email_id].ids).issubset(branch.ids):
            return None, []
        if any(previous[i].name not in (None, target.active_rule["name"]) for i in branch.ids if i in previous):
            return None, []
    if len(branch.ids) > MAX_PREVIEW:
        return branch, []
    rows = sorted(target.index.members(target.folder.path, branch.ids), key=lambda r: grouping.date_key(r.received_at, r.id))
    return branch, [dict(archive_id=r.id, subject=r.subject, sender=r.sender, folder=r.folder,
                         received_at=r.received_at.isoformat()) for r in rows]


@router.post("/archive/{email_id}/related")
async def propose(email_id: ArchiveId, data: Context, db: AsyncSession = Depends(get_db)):
    target = await scope(db, email_id, data)
    if len(target.config["rules"]) >= 12 and not target.active_rule:
        return {"proposal": None, "reason": "В папке уже 12 правил формирования веток. Освободите место в настройках папки."}
    proposal = await related_search.propose_rule(db, target.index, target.current, email_id)
    if not proposal:
        return {"proposal": None, "reason": "В архиве не нашлось достаточно признаков, чтобы предложить правило для этой ветки."}
    fresh = await scope(db, email_id, data)
    if (fresh.folder.path, fresh.current, fresh.config) != (target.folder.path, target.current, target.config):
        raise stale()
    raw, reason, evidence = proposal
    rule = proposed_rule(raw, fresh)
    if len(planned_rules(fresh, rule)) > 12:
        return {"proposal": None, "reason": "Для такого условия нужно дополнительное место в списке правил папки."}
    branch, messages = await projection(db, fresh, email_id, rule)
    if not branch or not evidence or not set(evidence).issubset(set(branch.ids) - set(fresh.current)):
        return {"proposal": None, "reason": "Предложенное условие не объединило исходную ветку с найденными письмами."}
    if not messages:
        return {"proposal": None, "reason": f"Условие объединило бы {len(branch.ids)} писем. Оно слишком широкое для подтверждения."}
    path = fresh.folder.path
    token = sign(PURPOSE, dict(owner=owner_key(), id=email_id, path=path, ctx=data.model_dump(), expires=int(time.time())+1800,
                      revision=fresh.config["revision"], current=digest(fresh.current), preview=digest(messages),
                      rule=digest(rule.model_dump())))
    return {"reason": reason, "proposal": dict(path=path, rule=rule.model_dump(), messages=messages,
                                              current_ids=fresh.current, evidence_ids=evidence, token=token)}


@router.post("/archive/{email_id}/related/confirm")
async def confirm(email_id: ArchiveId, data: Confirmation, db: AsyncSession = Depends(get_db)):
    claims = verified_claims(email_id, data)
    async with archive_move_slot():
        target = await scope(db, email_id, Context.model_validate(claims["ctx"]))
        if (target.folder.path != data.path or target.config["revision"] != claims["revision"]
                or digest(target.current) != claims["current"]):
            raise stale()
        branch, messages = await projection(db, target, email_id, data.rule)
        if not branch or not messages or digest(messages) != claims["preview"]:
            raise stale()
        config = folder_threading.Save(mode=target.config["mode"], revision=target.config["revision"],
                                     rules=planned_rules(target, data.rule))
        saved = await folder_threading.save_config(config, path=data.path, agent_folder_id=None, db=db)
    return {"path": data.path, "anchor_id": branch.anchor, "revision": saved["revision"]}
