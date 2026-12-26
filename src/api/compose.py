"""Owner-only drafts and two separately claimed delivery operations."""

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from email.utils import make_msgid
from pathlib import Path
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, raiseload

from src.api.workspace import MoveRoute
from src.config import settings
from src.db import ComposeDraft, Email, ReplyWait, get_db
from src.mail import compose_service as service
from src.mail.compose_signature import signed_body
from src.mail.archive_workspace import workspace_archive
from src.mail.draft_attachments import check_total_size, clear_uploaded_files
from src.mail.delivery_queue import GRACE_SECONDS, QUEUED, active_claims, identity, utc
from src.mail.events import mail_events
from src.mail.message_marks import owner_key
from src.mail.wait_reply import prepare_wait, validate_wait


def require_owner_session(request: Request):
    if not getattr(request.state, "panel_cookie_authenticated", False):
        raise HTTPException(403, detail="Войдите в почтовую панель.")


router = APIRouter(prefix="/compose", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
CLAIM_TIMEOUT = timedelta(minutes=3)
delivery_tasks: dict[str, asyncio.Task] = {}
logger = logging.getLogger(__name__)
SourceId = Annotated[int, Field(gt=0, le=2_147_483_647)]
PartId = Annotated[int, Field(ge=0, le=2_147_483_647)]
Address = Annotated[str, Field(min_length=1, max_length=320)]


class Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ArchivedSource(Input):
    archive_id: SourceId


class LiveSource(Input):
    read_binding: Annotated[str, Field(min_length=1, max_length=16384)]


Source = ArchivedSource | LiveSource


class Open(Input):
    source: Source
    mode: Literal["reply", "reply_all", "forward"]
    include_quote: bool = True
    plain_text: bool = False


class NewDraft(Input):
    plain_text: bool = False
    reminder_for: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]+$")
    request_id: str = Field(pattern=r"^[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")


class Lookup(Input):
    sources: list[Source] = Field(max_length=500)
    receipt_ids: list[Annotated[str, Field(min_length=1, max_length=36)]] = Field(default_factory=list, max_length=24)


class Version(Input):
    version: Annotated[int, Field(gt=0, le=2_147_483_647)]


class Edit(Version):
    plain_text: bool | None = None
    to: list[Address] = Field(max_length=100)
    cc: list[Address] = Field(default_factory=list, max_length=100)
    bcc: list[Address] = Field(default_factory=list, max_length=100)
    subject: str = Field(max_length=1000)
    body: str = Field(max_length=200000)
    body_html: str | None = Field(default=None, max_length=600000)
    attachment_ids: list[PartId] = Field(default_factory=list, max_length=500)
    wait_email: Address | None = None
    wait_date: date | None = None
    wait_timezone: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("wait_date", mode="before")
    @classmethod
    def calendar_day(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("Укажите дату напоминания.")
        return date.fromisoformat(value)


def conflict():
    return HTTPException(409, detail="Черновик изменился. Откройте сохранённую версию.")


def expired_claim(row):
    if row.id in delivery_tasks or any(key == row.id for key, _ in active_claims):
        return False
    stamp = row.updated_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return datetime.now(UTC) - stamp >= CLAIM_TIMEOUT


def delivery_state(row):
    state = row.status
    error = row.error
    if state == "preparing":
        state = "sending"
    elif state == "sending" and expired_claim(row):
        state, error = "unknown", "delivery_unknown"
    elif state == "copy_pending" and error is None and expired_claim(row):
        error = "copy_failed"
    elif state in {"copying", "copy_unknown"}:
        state = "copy_pending"
        error = "copy_unconfirmed" if row.status == "copy_unknown" or expired_claim(row) else "copy_in_progress"
    return state, error


def recipient_issues(row):
    """Use the same address parser and deduplication order as the MIME envelope."""
    seen, notes = {}, []
    for field in ("to", "cc", "bcc"):
        for index, value in enumerate(getattr(row, field)):
            try:
                address = service._address(value).casefold()
            except service.ComposeError:
                problem = "invalid"
            else:
                if address not in seen:
                    seen[address] = field
                    continue
                problem = "visible" if field == "bcc" and seen[address] != field else "duplicate"
            notes.append({"field": field, "index": index, "problem": problem})
    return notes


def validate_recipients(row):
    # A hidden recipient would otherwise survive deduplication as a visible
    # address. Reject this even if an old browser skips the review screen.
    if any(issue["problem"] == "visible" for issue in recipient_issues(row)):
        raise HTTPException(422, "Адрес из скрытой копии виден в другом поле. Уберите повтор перед отправкой.")


def present(row):
    state, error = delivery_state(row)
    plain_text = row.source.get("plain_text", False)
    body_html = None
    if not plain_text:
        body_html = row.body_html if row.body_html is not None else service._rich_body(row.body)
    # The canonical source (including its stamp and digest) stays server-side.
    src = {"archive_id": row.source_archive_id} if row.source_archive_id else {"live": True}
    return dict(id=row.id, version=row.version, status=state, error=error, mode=row.mode, **schedule_fields(row),
                source=None if row.mode == "new" else src,
                recipient_issues=recipient_issues(row) if state == "draft" else [],
                to=row.to, cc=row.cc, bcc=row.bcc, subject=row.subject, body=row.body,
                wait_email=row.wait_email, wait_date=row.wait_date, wait_timezone=row.wait_timezone,
                body_html=body_html, plain_text=plain_text, include_quote=row.source.get("include_quote", True),
                attachments=row.attachments, attachment_ids=row.attachment_ids,
                uploaded_files=[upload.summary() for upload in row.uploads],
                sent_folder=row.sent_folder, message_id=row.message_id,
                updated_at=row.updated_at if row.updated_at.tzinfo else row.updated_at.replace(tzinfo=UTC),
                detached=state == "copy_pending" and row.active_key is None)


async def owned(db, draft_id, *, status_only=False):
    query = select(ComposeDraft).where(
        ComposeDraft.id == draft_id, ComposeDraft.owner == owner_key(),
    ).execution_options(populate_existing=True)
    if status_only:
        # A long SMTP/IMAP operation is polled repeatedly. Keep body, HTML,
        # attachment metadata, recipients and the MIME blob out of these reads.
        query = query.options(load_only(ComposeDraft.id, ComposeDraft.version, ComposeDraft.status,
                                        ComposeDraft.error, ComposeDraft.updated_at, ComposeDraft.scheduled_at,
                                        ComposeDraft.timezone, raiseload=True),
                              raiseload(ComposeDraft.uploads))
    row = await db.scalar(query)
    if row is None:
        raise HTTPException(404, detail="Черновик не найден.")
    if row.status == "preparing" and expired_claim(row):
        # A stopped worker may have died before building MIME. Only the next
        # guarded transition can authorize SMTP, so restoring this draft is safe.
        await db.execute(update(ComposeDraft).where(
            ComposeDraft.id == draft_id, ComposeDraft.owner == owner_key(),
            ComposeDraft.status == "preparing", ComposeDraft.version == row.version,
        ).values(status="draft", error="prepare_failed", message_id=None,
                 version=ComposeDraft.version + 1, updated_at=datetime.now(UTC))
          .execution_options(synchronize_session=False))
        await db.commit()
        row = await db.scalar(query)
        if row is None:
            raise HTTPException(404, detail="Черновик не найден.")
    return row


def exact_archive_id(source, snapshot):
    if "archive_id" in source:
        return source["archive_id"]
    if snapshot is not None:
        row = snapshot.index.live_uids.get(source["folder"], {}).get(source["uid"])
        if row and row.uid_validity == source["uid_validity"]:
            return row.id
    return None


def location_key(source):
    # Scoped by owner in every database query. The wire/account stamp from
    # normalize_source has already authenticated any supplied live locator.
    value = ([source["archive_id"]] if "archive_id" in source else
             [source["folder"], source["uid_validity"], source["uid"]])
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def source_keys(source, snapshot):
    keys = [location_key(source)]
    archive_id = exact_archive_id(source, snapshot)
    if archive_id:
        keys.append(location_key({"archive_id": archive_id}))
        if snapshot:
            for alias in snapshot.index.aliases([archive_id])[archive_id]:
                keys.append(location_key(alias))
    return list(dict.fromkeys(keys))


def normalize(source):
    try:
        return service.normalize_source(source)
    except service.ComposeError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc


async def find_drafts(db, sources, mode=None, *, include_pending=False, receipt_ids=()):
    snapshot = workspace_archive.current(db)
    by_key, by_email = {}, {}
    for index, source in enumerate(sources):
        for key in source_keys(source, snapshot):
            by_key.setdefault(key, index)
        archive_id = exact_archive_id(source, snapshot)
        if archive_id:
            by_email.setdefault(archive_id, index)
    if not by_key:
        return []
    by_digest = {}
    if by_email:
        originals = await db.execute(select(Email.id, Email.raw_archive_path).where(
            Email.id.in_(by_email), Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None),
        ))
        for email_id, path in originals:
            by_digest.setdefault(Path(path).stem, by_email[email_id])
    matches = ComposeDraft.lookup_key.in_(by_key)
    if by_email:
        matches = or_(matches, ComposeDraft.source_archive_id.in_(by_email))
    if by_digest:
        # A draft can predate the first full archive scan. Its physical IMAP
        # location may already be gone when this exact original is opened.
        matches = or_(matches, and_(ComposeDraft.source_archive_id.is_(None),
                                    ComposeDraft.source["sha256"].as_string().in_(by_digest)))
    visible = ComposeDraft.active_key.is_not(None)
    if include_pending:
        visible = or_(visible, ComposeDraft.status.in_(("copy_pending", "copying", "copy_unknown")))
    if receipt_ids:
        visible = or_(visible, and_(ComposeDraft.status == "sent", ComposeDraft.id.in_(receipt_ids)))
    query = select(ComposeDraft).where(ComposeDraft.owner == owner_key(), visible, matches)
    if mode:
        query = query.where(ComposeDraft.mode == mode)
    rows = (await db.scalars(query.order_by(ComposeDraft.updated_at.desc(), ComposeDraft.id))).all()
    found = []
    for row in rows:
        index = by_key.get(row.lookup_key)
        if index is None:
            index = by_email.get(row.source_archive_id)
        if index is None:
            index = by_digest[row.source["sha256"]]
        found.append((row, index))
    return found


async def imported_original(db, source):
    digest = source.get("sha256", "")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    path = Path(settings.mail_storage_path).resolve() / digest[:2] / (digest + ".eml")
    return await db.scalar(select(Email.id).where(Email.raw_archive_path == str(path),
                                                 Email.archive_trashed_at.is_(None)).order_by(Email.id))


@router.post("/lookup")
async def lookup(data: Lookup, db: AsyncSession = Depends(get_db)):
    sources = [normalize(src.model_dump()) for src in data.sources]
    rows = await find_drafts(db, sources, include_pending=True, receipt_ids=data.receipt_ids)
    return {"drafts": [dict(present(row), source_index=index) for row, index in rows]}


@router.post("/new")
async def new_draft(data: NewDraft, db: AsyncSession = Depends(get_db)):
    owner = owner_key()
    draft_id = str(uuid5(NAMESPACE_URL, f"ai-mail-agent/compose/{owner}/{data.request_id.lower()}"))
    query = select(ComposeDraft).where(ComposeDraft.id == draft_id, ComposeDraft.owner == owner)
    existing = await db.scalar(query)
    if existing is not None:
        if existing.source.get("reminder_for") != data.reminder_for:
            raise conflict()
        return present(existing)
    body = await signed_body(db)
    source = {"plain_text": True} if data.plain_text else {}
    to, subject = [], ""
    if data.reminder_for is not None:
        # Trust only the owner's SMTP-confirmed wait and its matching receipt.
        # Neither the displayed thread title nor the original Cc/Bcc list is
        # part of the reminder. It remains editable, like any new message.
        original = (await db.execute(
            select(ReplyWait.message_id, ReplyWait.recipient, ComposeDraft.subject)
            .join(ComposeDraft, ComposeDraft.message_id == ReplyWait.message_id)
            .where(ReplyWait.owner == owner, ComposeDraft.owner == owner,
                   ReplyWait.message_id == data.reminder_for, ReplyWait.ended_at.is_(None))
        )).one_or_none()
        if original is None:
            raise HTTPException(404, detail="Ожидание завершено или недоступно.")
        source["reminder_for"] = original.message_id
        to = [original.recipient]
        topic = original.subject.strip() or "Без темы"
        subject = "Re: " + re.sub(r"^Re:\s*", "", topic, flags=re.I)[:996]
        body = f"Добрый день!\n\nВозвращаюсь к письму «{topic}». Подскажите, пожалуйста, есть ли ответ?" + body
    row = ComposeDraft(
        id=draft_id, owner=owner, mode="new", source=source, source_archive_id=None,
        lookup_key=draft_id, active_key=draft_id, version=1, status="draft",
        updated_at=datetime.now(UTC), to=to, cc=[], bcc=[], subject=subject, body=body,
        body_html=None if data.plain_text else service.text_as_html(body),
        attachments=[], attachment_ids=[], uploads=[],
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(query)
        if existing is None:
            raise
        if existing.source.get("reminder_for") != data.reminder_for:
            raise conflict()
        return present(existing)
    return present(row)


@router.get("/new")
async def list_new_drafts(offset: Annotated[int, Query(ge=0)] = 0,
                          limit: Annotated[int, Query(ge=1, le=100)] = 50,
                          all_modes: bool = False,
                          db: AsyncSession = Depends(get_db)):
    # Fetch only the picker fields, regardless of body or attachment size.
    query = select(ComposeDraft.id, ComposeDraft.mode, ComposeDraft.subject, ComposeDraft.to,
                   ComposeDraft.status, ComposeDraft.error, ComposeDraft.updated_at, ComposeDraft.version).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.status.not_in(("sent", "unknown_closed", *QUEUED)),
    )
    if not all_modes:
        query = query.where(ComposeDraft.mode == "new")
    query = query.order_by(ComposeDraft.updated_at.desc(), ComposeDraft.id).offset(offset).limit(limit + 1)
    rows = (await db.execute(query)).all()
    drafts = []
    for row in rows[:limit]:
        state, error = delivery_state(row)
        drafts.append(dict(id=row.id, mode=row.mode, subject=row.subject, to=row.to, status=state, error=error,
                           updated_at=row.updated_at, version=row.version))
    return {"drafts": drafts, "has_more": len(rows) > limit}


@router.post("/open")
async def open_draft(data: Open, db: AsyncSession = Depends(get_db)):
    source = normalize(data.source.model_dump())
    existing = await find_drafts(db, [source], data.mode)
    if existing:
        return present(existing[0][0])
    try:
        initial = await service.load_source(db, data.source.model_dump(), data.mode)
    except service.ComposeError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    saved_source = initial["source"]
    archive_id = source.get("archive_id") or await imported_original(db, saved_source)
    if archive_id:
        saved_source = {"archive_id": archive_id, "sha256": saved_source["sha256"]}
    # Freeze delivery options with the draft. They are not part of the source identity.
    if data.plain_text:
        saved_source["plain_text"] = True
    if data.mode != "forward" and not data.include_quote:
        saved_source["include_quote"] = False
    attachments = initial["attachments"]
    body = await signed_body(db, initial["body"])
    draft = ComposeDraft(
        id=str(uuid4()), owner=owner_key(), version=1, status="draft",
        lookup_key=location_key(saved_source), active_key=location_key(saved_source), source=saved_source, source_archive_id=archive_id,
        updated_at=datetime.now(UTC), mode=data.mode, to=initial["to"], cc=initial["cc"],
        bcc=initial.get("bcc", []), subject=initial["subject"], body=body,
        body_html=None if data.plain_text else service.text_as_html(body),
        attachments=attachments, attachment_ids=[item["id"] for item in attachments] if data.mode == "forward" else [],
        uploads=[],
    )
    db.add(draft)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await find_drafts(db, [source, saved_source], data.mode)
        if not existing:
            raise
        return present(existing[0][0])
    mail_events.changed()
    return present(draft)


class Schedule(Version):
    scheduled_at: datetime | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=80)
    delay_seconds: int = GRACE_SECONDS

    @field_validator("delay_seconds")
    @classmethod
    def allowed_delay(cls, value):
        if value not in (0, 5, 10, 15, 30, 60):
            raise ValueError("Выберите допустимую задержку отправки.")
        return value

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def absolute_time(cls, value):
        if value is None:
            return None
        if not isinstance(value, str) or len(value) > 48:
            raise ValueError("Укажите дату и время отправки.")
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                raise ValueError
            return utc(stamp)
        except (ValueError, OverflowError) as exc:
            raise ValueError("Проверьте время и часовой пояс.") from exc


def schedule_fields(row):
    if row.scheduled_at is None:
        return {}
    return {"scheduled_at": utc(row.scheduled_at), "timezone": row.timezone, "server_now": datetime.now(UTC)}


@router.get("/queue")
async def delivery_queue(db: AsyncSession = Depends(get_db)):
    # Never fetch bodies, envelope copies or the MIME blob for the outbox.
    d = ComposeDraft
    rows = (await db.execute(select(
        d.id, d.owner, d.mode, d.subject, d.to, d.version, d.status, d.updated_at,
        d.scheduled_at, d.timezone, d.error,
    ).where(
        d.owner == owner_key(), d.scheduled_at.is_not(None),
        d.status.not_in(("sent", "unknown_closed")), or_(d.status != "draft", d.error.is_not(None)),
    ).order_by(d.scheduled_at, d.id))).all()
    items = []
    for row in rows:
        status, error = delivery_state(row)
        items.append(dict(id=row.id, version=row.version, mode=row.mode, subject=row.subject, to=row.to,
                          status=status, error=error, scheduled_at=utc(row.scheduled_at), timezone=row.timezone,
                          updated_at=utc(row.updated_at)))
    return {"items": items, "server_now": datetime.now(UTC)}


def _validate_time(row, action, when):
    try:
        if action.scheduled_at:
            if not action.timezone or when <= datetime.now(UTC):
                raise HTTPException(422, "Выберите время отправки в будущем и часовой пояс.")
            when.astimezone(ZoneInfo(action.timezone))
        elif action.timezone:
            raise HTTPException(422, "Укажите время отправки.")
        if row.wait_date and row.wait_date < when.astimezone(ZoneInfo(row.wait_timezone or "UTC")).date():
            raise HTTPException(422, "Напоминание об ответе должно быть не раньше даты отправки.")
    except (ValueError, ZoneInfoNotFoundError, OverflowError, OSError) as exc:
        raise HTTPException(422, "Проверьте время отправки и часовой пояс.") from exc


def _wake(request):
    wake = getattr(request.app.state, "delivery_wakeup", None)
    if wake is not None:
        wake.set()
    mail_events.changed()


@router.post("/{draft_id}/queue", status_code=202)
async def enqueue(draft_id: str, action: Schedule, request: Request, db: AsyncSession = Depends(get_db)):
    row = await owned(db, draft_id)
    if row.status != "draft" or row.version != action.version:
        raise conflict()
    if action.scheduled_at is None and "scheduled_at" in action.model_fields_set:
        raise HTTPException(422, "Выберите время отправки.")
    if action.scheduled_at is not None and "delay_seconds" in action.model_fields_set:
        raise HTTPException(422, "Укажите время отправки или задержку.")
    try:
        validate_recipients(row)
        validate_wait(row)
        if action.scheduled_at:
            _validate_time(row, action, action.scheduled_at)
        # Freeze quoted and forwarded sources while still available. Store
        # only after the same draft version wins the guarded transition.
        sender = identity(row)
        mid = make_msgid(domain=service.sender_address().rsplit("@", 1)[1])
        raw, _, archive_id = await prepare_delivery(db, row, mid)
    except service.ComposeError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    except service.DeliveryRejected as exc:
        raise HTTPException(503, "Проверьте настройки SMTP.") from exc
    when = action.scheduled_at or datetime.now(UTC) + timedelta(seconds=action.delay_seconds)
    _validate_time(row, action, when)
    row = await transition(db, row, action.version, "draft", status="scheduled" if action.scheduled_at else "grace",
                           scheduled_at=when, timezone=action.timezone or "UTC", delivery_identity=sender,
                           outgoing=raw, source_archive_id=archive_id, message_id=mid, error=None)
    _wake(request)
    return present(row)


@router.post("/{draft_id}/cancel")
async def cancel_delivery(draft_id: str, action: Version, request: Request, db: AsyncSession = Depends(get_db)):
    row = await db.scalar(select(ComposeDraft).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.id == draft_id,
    ).with_for_update().options(raiseload(ComposeDraft.uploads)))
    if not row:
        raise HTTPException(404, "Письмо не найдено.")
    if row.status not in QUEUED or row.version != action.version or utc(row.scheduled_at) <= datetime.now(UTC):
        raise HTTPException(409, "Отмена недоступна. Обновите состояние отправки.")
    row = await transition(db, row, action.version, row.status, status="draft", error=None,
                           outgoing=None, message_id=None)
    _wake(request)
    return present(row)


@router.get("/{draft_id}")
async def get_draft(draft_id: str, db: AsyncSession = Depends(get_db)):
    return present(await owned(db, draft_id))


@router.get("/{draft_id}/status")
async def get_delivery_status(draft_id: str, db: AsyncSession = Depends(get_db)):
    row = await owned(db, draft_id, status_only=True)
    status, error = delivery_state(row)
    return {"id": row.id, "version": row.version, "status": status, "error": error, **schedule_fields(row)}


async def transition(db, row, version, expected_status, **changes):
    if (changes.get("status") in {"sent", "unknown_closed"} or
            changes.get("status", expected_status) == "draft" and changes.get("error") is None):
        changes.update(scheduled_at=None, timezone=None, delivery_identity=None)
    matched = await db.scalar(update(ComposeDraft).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.id == row.id,
        ComposeDraft.version == version, ComposeDraft.status == expected_status,
    ).values(**changes, version=version + 1, updated_at=datetime.now(UTC))
      .returning(ComposeDraft.id).execution_options(synchronize_session=False))
    if not matched:
        await db.rollback()
        raise conflict()
    if changes.get("status") in {"sent", "unknown_closed"}:
        await clear_uploaded_files(db, matched)
    await db.commit()
    return await owned(db, matched)


@router.put("/{draft_id}")
async def save(draft_id: str, edit: Edit, db: AsyncSession = Depends(get_db)):
    row = await owned(db, draft_id)
    if row.status != "draft" or row.version != edit.version:
        raise conflict()
    if any("\x00" in value for value in (edit.subject, edit.body, *edit.to, *edit.cc, *edit.bcc,
                                      edit.wait_email or "", edit.wait_timezone or "")):
        raise HTTPException(422, detail="Недопустимый символ в черновике.")
    selected = list(dict.fromkeys(edit.attachment_ids))
    if not set(selected).issubset(item["id"] for item in row.attachments):
        raise HTTPException(422, detail="Такого вложения нет в исходном письме.")
    if row.uploads:
        try:
            check_total_size(sum(file.size for file in row.uploads),
                             sum(part["size"] for part in row.attachments if part["id"] in selected))
        except service.ComposeError as exc:
            raise HTTPException(exc.status_code, detail=exc.detail) from exc
    # Older editors omit all three fields. Only explicit null clears a saved value.
    omitted = {"wait_email", "wait_date", "wait_timezone"} - edit.model_fields_set
    changes = edit.model_dump(exclude={"version", "attachment_ids", "plain_text"} | omitted)
    was_plain = row.source.get("plain_text", False)
    plain = was_plain if edit.plain_text is None else edit.plain_text
    if plain != was_plain:
        # Keep the verified locator, digest and quote preference in the same versioned update.
        changes["source"] = {**row.source, "plain_text": plain}
    if plain:
        changes["body_html"] = None
    elif edit.body_html is not None:
        changes["body_html"] = service.clean_editor_html(edit.body_html)
    elif was_plain:
        changes["body_html"] = service.text_as_html(edit.body)
    elif "body_html" not in edit.model_fields_set and row.body == edit.body:
        changes.pop("body_html")
    return present(await transition(db, row, edit.version, "draft", **changes, attachment_ids=selected, error=None))


@router.delete("/{draft_id}", status_code=204)
async def discard(draft_id: str, version: int, db: AsyncSession = Depends(get_db)):
    row = await owned(db, draft_id)
    matched = await db.scalar(delete(ComposeDraft).where(
        ComposeDraft.id == row.id, ComposeDraft.owner == owner_key(), ComposeDraft.version == version,
        ComposeDraft.status == "draft",
    ).returning(ComposeDraft.id).execution_options(synchronize_session=False))
    if not matched:
        raise conflict()
    await db.commit()
    mail_events.changed()
    return Response(status_code=204)


async def copy_accepted(db, row, wakeup):
    draft_id = row.id
    prior = row.status
    if prior == "sent" or (prior == "copying" and not expired_claim(row)):
        return present(row)
    if prior not in {"copy_pending", "copying", "copy_unknown"}:
        raise conflict()
    # After an interrupted APPEND, even an empty search may be too early to
    # prove failure. Only an unclaimed or definitely rejected copy may append.
    allow_append = prior == "copy_pending"
    row = await transition(db, row, row.version, prior, status="copying", error=None)
    claim_version = row.version
    raw = await db.scalar(select(ComposeDraft.outgoing).where(ComposeDraft.id == row.id))
    await db.commit()
    try:
        folder = await service.store_sent(db, row, raw, allow_append=allow_append)
    except service.CopyPending:
        state = "copy_pending" if allow_append else "copy_unknown"
        error = "copy_failed" if allow_append else "copy_unconfirmed"
    except Exception:
        state, error = "copy_unknown", "copy_unconfirmed"
    else:
        row = await transition(db, row, claim_version, "copying", status="sent", active_key=None,
                               outgoing=None, sent_folder=folder, error=None)
        workspace_archive.sent_copy_confirmed(folder)
        if wakeup is not None:
            wakeup.set()
        mail_events.changed()
        return present(row)
    await db.rollback()
    # rollback expires ORM state, including the primary key; re-fetch by the
    # immutable request ID before performing the guarded transition.
    row = await owned(db, draft_id)
    return present(await transition(db, row, claim_version, "copying", status=state, error=error))


async def prepare_delivery(db, row, message_id):
    archive_id = row.source_archive_id
    if row.mode != "new" and archive_id is None:
        # The exact original may have been archived and then expunged since the
        # draft was opened from IMAP. Re-use it without relying on a recycled UID.
        archive_id = await imported_original(db, row.source)
        if archive_id:
            row.source = {"archive_id": archive_id, **{
                key: row.source[key] for key in ("sha256", "plain_text", "include_quote") if key in row.source
            }}
    raw, recipients = await service.prepare_outgoing(db, row, message_id)
    return raw, recipients, archive_id


async def submit_delivery(db, row, message_id, raw, recipients, archive_id, wakeup):
    wait = await prepare_wait(db, row, message_id)
    row = await transition(db, row, row.version, row.status, status="sending", message_id=message_id,
                           outgoing=raw, source_archive_id=archive_id, error=None)
    claim_version = row.version
    await db.commit()
    try:
        await service.deliver(raw, recipients)
    except service.DeliveryRejected:
        return present(await transition(db, row, claim_version, "sending", status="draft",
                                        message_id=None, outgoing=None, error="delivery_rejected"))
    except Exception:
        # SMTP DATA can be accepted immediately before the connection breaks.
        # A stale client, retry or worker restart must never submit it again.
        return present(await transition(db, row, claim_version, "sending", status="unknown",
                                        error="delivery_unknown"))
    if wait is not None:
        # The receipt and the wait commit together, before the independent Sent copy.
        db.add(wait)
    row = await transition(db, row, claim_version, "sending", status="copy_pending")
    return await copy_accepted(db, row, wakeup)


async def deliver_in_background(bind, draft_id, version, wakeup):
    async with AsyncSession(bind=bind, expire_on_commit=False, autoflush=False) as db:
        row = await owned(db, draft_id)
        if row.version != version or row.status != "preparing":
            return
        message_id = row.message_id
        try:
            raw, recipients, archive_id = await prepare_delivery(db, row, message_id)
        except Exception:
            await db.rollback()
            row = await owned(db, draft_id)
            await transition(db, row, version, "preparing", status="draft",
                             error="prepare_failed", message_id=None)
            return
        await submit_delivery(db, row, message_id, raw, recipients, archive_id, wakeup)


def delivery_finished(task):
    if delivery_tasks.get(task.get_name()) is task:
        del delivery_tasks[task.get_name()]
    if not task.cancelled() and task.exception() is not None:
        logger.error("Background compose operation interrupted (%s)", type(task.exception()).__name__)


async def close_deliveries():
    if delivery_tasks:
        _, pending = await asyncio.wait(tuple(delivery_tasks.values()), timeout=5)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@router.post("/{draft_id}/send")
async def send(draft_id: str, action: Version, request: Request, response: Response,
               db: AsyncSession = Depends(get_db), background: bool = False):
    row = await owned(db, draft_id)
    if row.status != "draft":
        return present(row)
    if row.version != action.version:
        raise conflict()
    wakeup = getattr(request.app.state, "archive_wakeup", None)
    try:
        validate_recipients(row)
        validate_wait(row)
        message_id = make_msgid(domain=service.sender_address().rsplit("@", 1)[1])
        if not background:
            raw, recipients, archive_id = await prepare_delivery(db, row, message_id)
            return await submit_delivery(db, row, message_id, raw, recipients, archive_id, wakeup)
        service.delivery_headers(row)
    except service.ComposeError as exc:
        raise HTTPException(exc.status_code, detail=exc.detail) from exc
    except service.DeliveryRejected as exc:
        raise HTTPException(503, detail="Проверьте настройки SMTP.") from exc
    try:
        row = await transition(db, row, action.version, "draft", status="preparing", message_id=message_id, error=None)
    except HTTPException as exc:
        # Two simultaneous clicks may have read the editable version. Return
        # the winning claim only if the competing action started a delivery.
        current = await owned(db, draft_id)
        if exc.status_code == 409 and current.status != "draft":
            return present(current)
        raise
    task = asyncio.create_task(deliver_in_background(db.bind, draft_id, row.version, wakeup), name=draft_id)
    delivery_tasks[draft_id] = task
    task.add_done_callback(delivery_finished)
    response.status_code = 202
    return present(row)


@router.post("/{draft_id}/retry-copy")
async def retry_copy(draft_id: str, action: Version, request: Request, db: AsyncSession = Depends(get_db)):
    row = await owned(db, draft_id)
    if row.status == "sent" or (row.status == "copying" and not expired_claim(row)):
        return present(row)
    if row.version != action.version or row.status not in {"copy_pending", "copying", "copy_unknown"}:
        raise conflict()
    return await copy_accepted(db, row, getattr(request.app.state, "archive_wakeup", None))


@router.post("/{draft_id}/acknowledge-unknown")
async def acknowledge_unknown(draft_id: str, action: Version, db: AsyncSession = Depends(get_db)):
    """Close the old receipt after manual verification; never submit its bytes again."""
    row = await owned(db, draft_id)
    if row.status == "unknown_closed":
        return present(row)
    if row.version != action.version or not (
        row.status == "unknown" or (row.status == "sending" and expired_claim(row))
    ):
        raise conflict()
    return present(await transition(db, row, action.version, row.status, status="unknown_closed",
                                    active_key=None, outgoing=None, error="delivery_unknown"))


@router.post("/{draft_id}/release-copy")
async def release_copy(draft_id: str, action: Version, db: AsyncSession = Depends(get_db)):
    """Keep the delivered MIME and its retry action while allowing another draft."""
    row = await owned(db, draft_id)
    if row.active_key is None and row.status in {"copy_pending", "copy_unknown", "copying", "sent"}:
        return present(row)
    interrupted = row.status == "copying" and expired_claim(row)
    if row.version != action.version or not (row.status in {"copy_pending", "copy_unknown"} or interrupted):
        raise conflict()
    state = "copy_unknown" if interrupted else row.status
    return present(await transition(db, row, action.version, row.status, active_key=None, status=state))
