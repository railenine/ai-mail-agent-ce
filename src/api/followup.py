"""Private planner. Use the same exact message identities as the task desk."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import require_owner_session
from src.api.flag_tasks import _current, _live_key
from src.api.workspace import MoveRoute
from src.config import settings
from src.db import Email, EmailMailbox, MailPlan, ReplyWait, get_db
from src.db.archive_models import LiveMailMark
from src.mail.archive_workspace import workspace_archive
from src.mail.message_marks import account_key, batches, owner_key
from src.mail.wait_reply import reconcile_waits

router = APIRouter(prefix="/followup", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
UID = Annotated[int, Field(gt=0, le=4294967295, strict=True)]
ID = Annotated[int, Field(gt=0, le=2147483647, strict=True)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(Input):
    archive_id: ID | None = None
    folder: str | None = Field(default=None, min_length=1, max_length=1024)
    uid_validity: UID | None = None
    uid: UID | None = None

    @model_validator(mode="after")
    def one_identity(self):
        parts = (self.folder, self.uid_validity, self.uid)
        if (self.archive_id and any(parts)) or (not self.archive_id and not all(parts)):
            raise ValueError("Choose one exact message")
        return self


class Deadline(Input):
    action: Literal["date"]
    target: Target
    due_date: date | None
    remind_at: AwareDatetime | None
    timezone: str = Field(min_length=1, max_length=80)


class Snooze(Input):
    action: Literal["snooze"]
    target: Target
    until: AwareDatetime | None


class Mute(Input):
    action: Literal["mute", "quiet"]
    origin_folder: str | None = Field(default=None, max_length=1024)
    target: Target
    muted: bool = Field(strict=True)


class Wait(Input):
    action: Literal["wait"]
    message_id: str = Field(min_length=1, max_length=255)
    end: bool = Field(default=False, strict=True)
    remind_on: date | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=80)


def utc(value):
    return value.replace(tzinfo=UTC) if value and not value.tzinfo else value


def zone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, TypeError, OSError):
        raise HTTPException(422, "Unknown time zone") from None


def wait_data(row):
    return dict(message_id=row.message_id, recipient=row.recipient, remind_on=row.remind_on,
                timezone=row.timezone, ended_at=utc(row.ended_at), reply_id=row.reply_id, archive_id=row.email_id)


def date_data(row):
    return dict(due_date=row.due_date, remind_at=utc(row.remind_at), timezone=row.timezone)


def stale():
    return HTTPException(409, "Refresh this message before changing its schedule")


def location(folder, epoch, uid):
    return dict(folder=folder, uid_validity=epoch, uid=uid)


async def target_plan(db, target, owner, task):
    eid = target.archive_id
    folder, epoch, uid = target.folder, target.uid_validity, target.uid
    if not eid:
        if not settings.imap_enabled or not _current(workspace_archive.verified_catalog(db), folder, epoch):
            raise stale()
        eid = await db.scalar(select(EmailMailbox.email_id).where(
            EmailMailbox.folder == folder, EmailMailbox.uid_validity == epoch, EmailMailbox.uid == uid))
    if eid:
        email = (await db.execute(select(Email.follow_up).where(
            Email.id == eid, Email.archive_trashed_at.is_(None)).with_for_update())).first()
        if not email or task and not email.follow_up:
            raise stale()
        key = f"archive-{eid}"
    else:
        mark = await db.get(LiveMailMark, (account_key(), folder, epoch, uid))
        if task and (not mark or not mark.follow_up):
            raise stale()
        key = _live_key(folder, epoch, uid)
    plan = await db.get(MailPlan, (owner, key), with_for_update=True)
    if not plan:
        plan = MailPlan(owner=owner, key=key, email_id=eid, muted=False)
        if not eid:
            plan.folder, plan.epoch, plan.uid = folder, epoch, uid
        db.add(plan)
    return plan


@router.patch("")
async def change(data: Annotated[Deadline | Snooze | Mute | Wait, Field(discriminator="action")],
                 db: AsyncSession = Depends(get_db)):
    now, owner = datetime.now(UTC), owner_key()
    if isinstance(data, Wait):
        row = await db.scalar(select(ReplyWait).where(
            ReplyWait.owner == owner, ReplyWait.message_id == data.message_id).with_for_update())
        if not row or row.ended_at:
            raise stale()
        if data.end:
            row.ended_at = now
        elif data.remind_on and data.remind_on >= now.astimezone(zone(data.timezone)).date():
            row.remind_on, row.timezone = data.remind_on, data.timezone
        else:
            raise HTTPException(422, "Select a date today or later")
        result = {"wait": wait_data(row)}
    else:
        plan = await target_plan(db, data.target, owner, isinstance(data, Deadline))
        if isinstance(data, Deadline):
            zone(data.timezone)
            if data.remind_at and (not data.due_date or data.remind_at <= now):
                raise HTTPException(422, "Choose a future reminder and a deadline")
            plan.due_date, plan.timezone = data.due_date, data.timezone
            plan.remind_at = data.remind_at.astimezone(UTC) if data.remind_at else None
        elif isinstance(data, Snooze):
            if data.until and data.until <= now:
                raise HTTPException(422, "Choose a future wake time")
            plan.until = data.until.astimezone(UTC) if data.until else None
        elif data.action == "quiet":
            plan.quiet_thread = data.muted
            plan.origin_folder = data.origin_folder if data.muted else None
        else:
            plan.muted = data.muted
        result = date_data(plan)
        if not (plan.due_date or plan.muted or plan.quiet_thread or plan.until):
            if plan in db.new:
                db.expunge(plan)
            else:
                await db.delete(plan)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise stale() from None
    return result


async def promote(db, owner):
    # The importer may attach an exact live UID after its schedule was set.
    # Never carry dates over to a recycled UID with a different epoch.
    pending = (await db.execute(select(MailPlan, EmailMailbox.email_id).join(EmailMailbox, and_(
        EmailMailbox.folder == MailPlan.folder, EmailMailbox.uid_validity == MailPlan.epoch,
        EmailMailbox.uid == MailPlan.uid,
    )).where(MailPlan.owner == owner, MailPlan.email_id.is_(None)).with_for_update(of=MailPlan))).all()
    if not pending:
        return
    merged = {}
    for plan, eid in pending:
        key = f"archive-{eid}"
        other = merged.get(key) or await db.get(MailPlan, (owner, key), with_for_update=True)
        if other:
            if not other.due_date:
                other.due_date, other.remind_at, other.timezone = plan.due_date, plan.remind_at, plan.timezone
            other.until = other.until or plan.until
            other.muted |= plan.muted
            if plan.quiet_thread:
                other.quiet_thread, other.origin_folder = True, plan.origin_folder
            await db.delete(plan)
        else:
            plan.email_id, plan.key = eid, key
            plan.uid = plan.epoch = plan.folder = None
            merged[key] = plan
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise stale() from None


@router.get("")
async def summary(db: AsyncSession = Depends(get_db)):
    owner = owner_key()
    await reconcile_waits(db)
    await promote(db, owner)
    recent = datetime.now(UTC) - timedelta(days=1)
    waits = [wait_data(w) for w in await db.scalars(select(ReplyWait).where(
        ReplyWait.owner == owner, ReplyWait.ended_at.is_(None) | (ReplyWait.ended_at >= recent) |
        ReplyWait.email_id.in_(select(Email.id).where(Email.follow_up.is_not(None)))))]
    records = (await db.scalars(select(MailPlan).where(
        MailPlan.owner == owner, MailPlan.muted | MailPlan.quiet_thread |
        MailPlan.due_date.is_not(None) | (MailPlan.until >= recent)))).all()
    wanted = {p.email_id for p in records if p.email_id} | {w["archive_id"] for w in waits if w["archive_id"]}
    items = {}
    for chunk in batches(wanted):
        rows = await db.execute(select(Email.id, Email.subject, Email.follow_up).where(
            Email.id.in_(chunk), Email.archive_trashed_at.is_(None)))
        for eid, subject, flag in rows:
            items[eid] = dict(archive_id=eid, subject=subject, follow_up=flag, live_keys=[])
        links = await db.execute(select(EmailMailbox).where(EmailMailbox.email_id.in_(chunk)))
        for link, in links:
            if link.email_id in items:
                items[link.email_id]["live_keys"].append(location(link.folder, link.uid_validity, link.uid))
    catalog = workspace_archive.verified_catalog(db)
    live = []
    for p in records:
        if p.email_id:
            item = items.get(p.email_id)
            if not item:
                continue
        else:
            if not settings.imap_enabled or not _current(catalog, p.folder, p.epoch):
                continue
            mark = await db.get(LiveMailMark, (account_key(), p.folder, p.epoch, p.uid))
            item = dict(archive_id=None, subject=mark.subject if mark else p.folder,
                        follow_up=mark.follow_up if mark else None, live_keys=[location(p.folder, p.epoch, p.uid)])
            live.append(item)
        item.update(date_data(p), muted=p.muted, until=utc(p.until))
        if p.quiet_thread:
            item["quiet_thread"] = True
    orphan = []
    for w in waits:
        if w["archive_id"] in items:
            items[w["archive_id"]]["wait"] = w
        elif not w["ended_at"]:
            orphan.append(w)

    # A muted thread follows the actual conversation, including replies that
    # were imported later, without changing any messages or folder contents.
    roots = {p.email_id: p.origin_folder for p in records if p.quiet_thread and p.email_id in items}
    if roots:
        snapshot = await workspace_archive.for_read(db, allow_cold=True)
        if snapshot and snapshot.index:
            index = snapshot.index
            cargo = {folder.path for folder in index.folders if folder.by_cargo}
            for eid, path in roots.items():
                group = index.groups.get(path in cargo, {}).get(eid, [eid])
                items[eid]["quiet_ids"] = group
                for member in group:
                    if member in items:
                        items[member]["quiet"] = True
                items[eid]["quiet_keys"] = [
                    location(loc.folder, loc.uid_validity, loc.uid)
                    for mid in group for loc in index.locations.get(mid, ()) if loc.uid is not None
                ]
    return dict(items=[*items.values(), *live], pending=orphan)


class Choices(Input):
    targets: list[Target] = Field(min_length=1, max_length=250)


@router.post("/choices")
async def choices(data: Choices, db: AsyncSession = Depends(get_db)):
    ids = {t.archive_id for t in data.targets if t.archive_id}
    locations = [(t.folder, t.uid_validity, t.uid) for t in data.targets if t.uid]
    links = {}
    if locations:
        from sqlalchemy import tuple_
        m = EmailMailbox
        links = {(r.folder, r.uid_validity, r.uid): r.email_id for r in await db.scalars(
            select(m).where(tuple_(m.folder, m.uid_validity, m.uid).in_(locations)))}
    info = {r.id: dict(subject=r.subject, sender=r.sender, received_at=utc(r.received_at))
            for r in await db.execute(select(Email.id, Email.subject, Email.sender, Email.received_at)
                                      .where(Email.id.in_(ids | set(links.values())), Email.archive_trashed_at.is_(None)))}
    return {"items": [info.get(t.archive_id or links.get((t.folder, t.uid_validity, t.uid))) for t in data.targets]}
