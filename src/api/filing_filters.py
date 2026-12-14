"""Owner-controlled rules that file existing and incoming IMAP messages."""
from typing import Literal
import unicodedata
from collections import Counter, defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import agent_folders, workspace, workspace_move
from src.api.compose import require_owner_session
from src.config import settings
from src.db import Email, EmailMailbox, get_db
from src.db.archive_models import ImapFilingConfig, ImapFilingCursor, ImapFilingReceipt, PhysicalArchiveFolder
from src.mail.archive_workspace import workspace_archive
from src.mail.filing_filters import filing_columns, match_filing_row
from src.mail.folders import is_move_target
from src.mail.imap_move import IMAPMoveError, mailbox_wire_key, move_folder_listing
from src.mail.message_marks import account_key

router = APIRouter(prefix="/filing-filters", route_class=workspace.MoveRoute,
                   dependencies=[Depends(require_owner_session)])
PREVIEW_LIMIT = 100


class FilingRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=80)
    destination: str = Field(min_length=1, max_length=1024)
    enabled: bool
    match: Literal["all", "any"]
    filters: list[agent_folders.Rule] = Field(min_length=1, max_length=8)

    @field_validator("name", "destination")
    @classmethod
    def valid_label(cls, value):
        if not value.strip() or any(unicodedata.category(c) in {"Cc","Cs"} for c in value):
            raise ValueError("Invalid name")
        return value


class FilingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: Literal["all"] = "all"
    rules: list[FilingRule]
    revision: int = Field(default=0, ge=0, le=2_147_483_646)

    @model_validator(mode="after")
    def distinct_names(self):
        if len({r.name.strip().casefold() for r in self.rules}) != len(self.rules):
            raise ValueError("Duplicate rule name")
        return self


class FilingSave(FilingSettings):
    revision: int = Field(ge=0, le=2_147_483_646)
    retry_skipped: bool = False


def present(current):
    return {"source":"all", "rules":current.rules if current else [], "revision":current.revision if current else 0,
            "last_error":current.last_error if current else None, "last_error_uid":current.last_error_uid if current else None,
            "last_error_folder":current.last_error_folder if current else None}


def conflict(code):
    return HTTPException(409, detail={"code":code})


async def available_destinations(db, client):
    # Keep raw LIST multiplicity: an ambiguous display path or wire identity is unsafe to file into.
    folders = move_folder_listing(await client.move_folder_listing())
    reserved = set(await db.scalars(select(PhysicalArchiveFolder.path)))
    keys = Counter(mailbox_wire_key(folder) for folder in folders)
    paths = Counter(folder.path for folder in folders)
    eligible = {}
    for folder in folders:
        if folder.path in reserved or not is_move_target(folder) or paths[folder.path] != 1 or keys[mailbox_wire_key(folder)] != 1:
            continue
        try:
            folder.quoted_name()
        except ValueError:
            continue
        eligible[folder.path] = folder
    return eligible


def require_filing_available():
    workspace._require_moves()
    if not settings.mail_sync_on_start:
        raise HTTPException(409, detail={"code":"archive_sync_disabled"})


@router.get("")
async def current_settings(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return present(await db.get(ImapFilingConfig, account_key()))


@router.get("/destinations")
async def destinations(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    require_filing_available()
    try:
        async with workspace.imap_session() as client:
            folders = await available_destinations(db, client)
    except IMAPMoveError as exc:
        raise workspace._move_error(exc) from exc
    return {"destinations":sorted(folders, key=str.casefold)}


async def verified_epochs(db, paths):
    require_filing_available()
    try:
        async with workspace.imap_session() as client:
            boxes = await available_destinations(db, client)
            if not paths.issubset(boxes):
                raise conflict("destination_unavailable")
            epochs = {}
            for path in sorted(paths):
                epoch, _ = await client.examine_move_folder(boxes[path], error="destination_unavailable")
                epochs[path] = epoch
            return epochs
    except IMAPMoveError as exc:
        raise workspace._move_error(exc) from exc


@router.put("")
async def save_settings(data: FilingSave, request: Request, db: AsyncSession = Depends(get_db)):
    key = account_key()
    rules = [r.model_dump() for r in data.rules]
    paths = {r.destination for r in data.rules if r.enabled}
    async with workspace_move.archive_move_slot():
        current = await db.scalar(select(ImapFilingConfig).where(
            ImapFilingConfig.account == key).with_for_update())
        if data.revision != (current.revision if current else 0):
            raise conflict("filing_changed")
        identical = rules == (current.rules if current else [])
        if data.retry_skipped and not identical:
            raise conflict("retry_requires_saved_rules")
        # Saving an unchanged editor must never override a person's manual re-filing.
        if identical and not (data.retry_skipped and current and current.last_error):
            return present(current)
        epochs = await verified_epochs(db, paths) if paths else {}
        # Retrying the same rules re-scans skipped UIDs; successful move receipts remain valid.
        revision = data.revision if data.retry_skipped else data.revision + 1
        current = await persist_rules(db, current, rules, epochs, revision)
    if paths:
        wake_filing(request)
    return present(current)


def wake_filing(request):
    wakeup = getattr(request.app.state, "archive_wakeup", None)
    if wakeup is not None:
        wakeup.set()


async def persist_rules(db, current, rules, epochs, revision, *, preserve_confirmed=False):
    """Caller owns the folder lock and has checked the expected revision and destinations."""
    key = account_key()
    values = dict(rules=rules, destination_epochs=epochs, revision=revision, next_after_folder=None)
    if not preserve_confirmed or current is None:
        values.update(last_error=None, last_error_folder=None, last_error_uid=None)
    try:
        if current is None:
            current = ImapFilingConfig(account=key, **values)
            db.add(current)
        else:
            previous = current.revision
            changed = await db.execute(update(ImapFilingConfig).where(
                ImapFilingConfig.account == key, ImapFilingConfig.revision == previous).values(**values))
            if changed.rowcount != 1:
                await db.rollback()
                raise conflict("filing_changed")
            if preserve_confirmed:
                await db.execute(update(ImapFilingReceipt).where(ImapFilingReceipt.account == key,
                    ImapFilingReceipt.revision == previous, ImapFilingReceipt.state == "confirmed").values(revision=revision))
        await db.execute(delete(ImapFilingCursor).where(ImapFilingCursor.account == key))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise conflict("filing_changed") from exc
    return current


@router.post("/preview")
async def preview(data: FilingSettings, db: AsyncSession = Depends(get_db)):
    rules = [r.model_dump() for r in data.rules]
    snapshot = workspace_archive.verified_catalog(db)
    if not snapshot:
        raise conflict("sync_required")
    reserved = set(await db.scalars(select(PhysicalArchiveFolder.path)))
    sources = [(f.path,snapshot.coverage[f.path].validity) for f in snapshot.folders
               if f.path in snapshot.coverage and f.path not in reserved and is_move_target(f)]
    has_location = select(EmailMailbox.id).where(EmailMailbox.email_id == Email.id,
                       tuple_(EmailMailbox.folder, EmailMailbox.uid_validity).in_(sources)).exists()
    ids = list(await db.scalars(select(Email.id).where(has_location, Email.raw_archive_path.is_not(None),
                        Email.archive_trashed_at.is_(None)).order_by(Email.received_at.desc(), Email.id.desc())
                        .limit(PREVIEW_LIMIT + 1)))
    truncated = len(ids) > PREVIEW_LIMIT
    ids = ids[:PREVIEW_LIMIT]
    observed_epochs = dict(sources)
    placements = defaultdict(dict)
    for email_id, folder, count in await db.execute(select(EmailMailbox.email_id, EmailMailbox.folder, func.count())
            .where(EmailMailbox.email_id.in_(ids), EmailMailbox.folder.in_(observed_epochs))
            .group_by(EmailMailbox.email_id, EmailMailbox.folder)):
        placements[email_id][folder] = count
    current = await db.get(ImapFilingConfig, account_key())
    processed = set()
    unresolved = set()
    expected_epochs = observed_epochs
    if current and current.rules == rules:
        expected_epochs = current.destination_epochs
    if current and ids:
        receipts = await db.execute(select(ImapFilingReceipt.email_id, ImapFilingReceipt.state,
                                           ImapFilingReceipt.revision).where(
            ImapFilingReceipt.account == current.account, ImapFilingReceipt.email_id.in_(ids)))
        for email_id, state, revision in receipts:
            if state != "confirmed":
                unresolved.add(email_id)
            elif current.rules == rules and revision == current.revision:
                processed.add(email_id)
    statement = select(*filing_columns(rules)).where(Email.id.in_(ids))
    groups = {r["name"]:{"name":r["name"],"destination":r["destination"],"messages":0} for r in rules}
    unreadable = already = unavailable = 0
    rows = await db.stream(statement.execution_options(yield_per=4))
    try:
        async for row in rows:
            rule, incomplete = await match_filing_row(row, rules)
            if incomplete:
                unreadable += 1
                continue
            if not rule:
                continue
            destination = rule["destination"]
            positions = placements[row.id]
            if row.id in unresolved:
                unavailable += 1
            elif set(positions) == {destination}:
                already += 1
            elif row.id not in processed:
                if (sum(positions.values()) != 1 or destination not in observed_epochs
                        or expected_epochs.get(destination) != observed_epochs[destination]):
                    unavailable += 1
                else:
                    groups[rule["name"]]["messages"] += 1
    finally:
        await rows.close()
    return {"scope":"recent_server_mail","examined":len(ids),"truncated":truncated,"unreadable":unreadable,
            "already_in_destination":already,"unavailable":unavailable,"groups":list(groups.values())}
