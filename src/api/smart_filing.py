"""Hermes proposes ordinary filing rules. The owner approves their actual effects."""
import hashlib
import time
from collections import Counter
from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import filing_filters as filing
from src.api import workspace, workspace_move
from src.api.compose import require_owner_session
from src.db import Email, EmailMailbox, get_db
from src.db.archive_models import ArchivedFolderMembership, ImapFilingConfig, ImapFilingReceipt, PhysicalArchiveFolder
from src.mail import smart_filing
from src.mail.archive_workspace import workspace_archive
from src.mail.filing_filters import filing_columns, match_filing_row
from src.mail.folders import is_move_target
from src.mail.message_marks import account_key, owner_key
from src.mail.preview_signature import digest, packed, sign, unpack

router = APIRouter(prefix="/smart-filing", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
PURPOSE = b"smart-filing-v1:"
PAGE_SIZE = 200


class Folder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=1024)


class Confirmation(Folder):
    rules: list[filing.FilingRule] = Field(min_length=1, max_length=4)
    token: str = Field(min_length=1, max_length=2048)


class Page(Confirmation):
    offset: int = Field(ge=1)


@dataclass
class Projection:
    messages: list = field(default_factory=list)
    paths: set = field(default_factory=set)
    total: int = 0
    fingerprint: str = ""

    def page(self, offset):
        end = offset + len(self.messages)
        return {"messages": self.messages, "total": self.total, "next_offset": end if end < self.total else None}


def stale():
    return HTTPException(409, detail="Письма, папки или правила изменились. Обновите предложение.")


async def catalog(db, path):
    filing.require_filing_available()
    snapshot = workspace_archive.verified_catalog(db)
    if not snapshot or not snapshot.move_enabled or workspace.archive_status["state"] not in {"ready", "folder_conflict"}:
        raise HTTPException(409, detail="Дождитесь завершения синхронизации и повторите поиск.")
    reserved = set(await db.scalars(select(PhysicalArchiveFolder.path)))
    counts = Counter(folder.path for folder in snapshot.folders)
    epochs = {folder.path: snapshot.coverage[folder.path].validity for folder in snapshot.folders
              if is_move_target(folder) and not folder.folder_conflict and folder.path not in reserved
              and folder.path in snapshot.coverage and counts[folder.path] == 1}
    if path not in epochs:
        raise HTTPException(409, detail="Выберите обычную синхронизированную папку почтового сервера.")
    return epochs


async def moves_after_save(db, combined, observed, approved, revision, offset=0):
    """Scan all archived live originals by the same first-match and copy policy as the worker."""
    location = EmailMailbox
    member = ArchivedFolderMembership
    receipt = ImapFilingReceipt
    # Multiple UIDs, even in one ordinary folder, are ambiguous. A Sent copy may coexist.
    unambiguous = (select(location.email_id).where(location.folder.in_(observed))
                   .group_by(location.email_id).having(func.count() == 1))
    handled = select(receipt.email_id).where(receipt.account == account_key(), receipt.email_id == Email.id,
            (receipt.revision == revision) | (receipt.state != "confirmed")).exists()
    stmt = (select(*filing_columns(combined), Email.received_at, location.folder, location.uid, location.uid_validity)
            .select_from(Email).join(location, location.email_id == Email.id)
            .join(member, and_(member.email_id == Email.id, member.folder == location.folder))
            .where(Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None), ~handled,
                   location.email_id.in_(unambiguous), tuple_(location.folder, location.uid_validity).in_(observed.items()))
            .order_by(Email.received_at.desc(), Email.id.desc()))
    result = Projection()
    fingerprint = hashlib.sha256()
    text_rules = any(r["enabled"] and any(f["field"] == "text" for f in r["filters"]) for r in combined)
    rows = await db.stream(stmt.execution_options(yield_per=8 if text_rules else 256))
    try:
        async for row in rows:
            rule, incomplete = await match_filing_row(row, combined)
            if incomplete or not rule:
                continue
            destination = rule["destination"]
            if (destination == row.folder or destination not in observed
                    or observed[destination] != approved.get(destination)):
                continue
            item = dict(archive_id=row.id, subject=row.subject, sender=row.sender, received_at=row.received_at.isoformat(),
                        source=row.folder, destination=destination, rule_name=rule["name"])
            fingerprint.update(packed([item, row.uid_validity, row.uid, observed[destination]]))
            if offset <= result.total < offset + PAGE_SIZE:
                result.messages.append(item)
            result.paths.update((row.folder, destination))
            result.total += 1
    finally:
        await rows.close()
    result.fingerprint = fingerprint.hexdigest()
    return result


def destination_epochs(current, proposed, observed):
    epochs = dict(current.destination_epochs) if current else {}
    for rule in proposed:
        path = rule["destination"]
        if path not in observed or epochs.get(path, observed[path]) != observed[path]:
            raise stale()
        epochs[path] = observed[path]
    return epochs


def signed_context(path, rules):
    return digest([owner_key(), path, rules])


@router.post("/propose")
async def propose(data: Folder, db: AsyncSession = Depends(get_db)):
    observed = await catalog(db, data.path)
    current = await db.get(ImapFilingConfig, account_key())
    revision = current.revision if current else 0
    existing = current.rules if current else []
    choices = sorted((p for p in observed if p != data.path), key=str.casefold)
    result = await smart_filing.suggest_rules(db, data.path, choices, existing) if choices else []
    if not result:
        return {"reason":"Подходящих новых правил для этой папки пока нет.", "rules":[], "messages":[], "token":None}
    observed = await catalog(db, data.path)
    current = await db.get(ImapFilingConfig, account_key(), populate_existing=True)
    if revision != (current.revision if current else 0):
        raise stale()
    additions = [rule.model_dump() for rule, _ in result]
    epochs = destination_epochs(current, additions, observed)
    projected = await moves_after_save(db, existing + additions, observed, epochs, revision)
    context = signed_context(data.path, additions)
    targets = {r["destination"]: epochs[r["destination"]] for r in additions}
    token = sign(PURPOSE, dict(context=context, expires=int(time.time()) + 1800, revision=revision,
                               fingerprint=projected.fingerprint, epochs=digest(targets), source_epoch=observed[data.path]))
    return {"reason":"Предложения Hermes по примерам из папок.",
            "rules":[{"rule":rule.model_dump(), "reason":reason} for rule, reason in result],
            **projected.page(0), "token":token}


def verified_claims(data):
    additions = [r.model_dump() for r in data.rules]
    try:
        claims = unpack(PURPOSE, data.token)
        if claims["expires"] <= time.time() or claims["context"] != signed_context(data.path, additions):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise stale() from None
    return additions, claims


async def reviewed_plan(db, data, additions, claims, *, offset=0, for_update=False):
    current = await db.get(ImapFilingConfig, account_key(), with_for_update=for_update, populate_existing=True)
    revision = current.revision if current else 0
    if revision != claims["revision"]:
        raise stale()
    observed = await catalog(db, data.path)
    epochs = destination_epochs(current, additions, observed)
    targets = {r["destination"]: epochs[r["destination"]] for r in additions}
    if digest(targets) != claims["epochs"] or observed[data.path] != claims["source_epoch"]:
        raise stale()
    combined = (current.rules if current else []) + additions
    projection = await moves_after_save(db, combined, observed, epochs, revision, offset)
    if projection.fingerprint != claims["fingerprint"] or claims["expires"] <= time.time():
        raise stale()
    return current, observed, epochs, combined, projection


@router.post("/page")
async def page(data: Page, db: AsyncSession = Depends(get_db)):
    additions, claims = verified_claims(data)
    *_, projected = await reviewed_plan(db, data, additions, claims, offset=data.offset)
    if data.offset >= projected.total:
        raise HTTPException(422, detail="Страница за пределами предпросмотра.")
    return projected.page(data.offset)


@router.post("/confirm")
async def confirm(data: Confirmation, request: Request, db: AsyncSession = Depends(get_db)):
    additions, claims = verified_claims(data)
    async with workspace_move.archive_move_slot():
        current, observed, epochs, combined, projected = await reviewed_plan(db, data, additions, claims, for_update=True)
        paths = {data.path, *projected.paths, *(r["destination"] for r in additions)}
        fresh = await filing.verified_epochs(db, paths)
        if any(fresh[path] != observed[path] for path in paths):
            raise stale()
        revision = claims["revision"] + 1
        await filing.persist_rules(db, current, combined, epochs, revision, preserve_confirmed=True)
    filing.wake_filing(request)
    return {"saved":len(additions), "revision":revision, "queued":projected.total}
