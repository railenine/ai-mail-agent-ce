"""Browse archive attachment metadata. Original MIME bytes are verified only on open."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from pydantic import Field, model_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import Input, SourceId, require_owner_session
from src.api.mail_search import _contains
from src.api.mail_settings import private
from src.api.search_conditions import Term, Zone
from src.api.thread_files import source_ref
from src.db import ArchivedFolderMembership, Email, EmailMailbox, EmailReaderHeaders, get_db
from src.mail.archive_workspace import message_read_locations
from src.mail.attachment_indicators import has_attachments

router = APIRouter(prefix="/file-library", route_class=workspace.MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])
PAGE_SIZE = 50


class LibraryQuery(Input):
    q: Term = ""
    sender: Term = ""
    folder: str = Field(default="", max_length=1024, pattern=r"^[^\x00-\x1f\x7f]*$")
    kind: Literal["", "spreadsheet", "image", "document", "other"] = ""
    start: str = Field(default="", pattern=r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2})?$")
    end: str = Field(default="", pattern=r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2})?$")
    timezone: Zone = "UTC"
    offset: int = Field(default=0, ge=0, le=2_147_483_647)
    archive_ids: list[SourceId] | None = Field(default=None, min_length=1, max_length=5000)

    @model_validator(mode="after")
    def valid_dates(self):
        for day in (self.start, self.end):
            if day and not 1 < date.fromisoformat(day).year < 9999:
                raise ValueError("Invalid date")
        if self.end and self.start > self.end:
            raise ValueError("Inverted range")
        return self

    def midnight(self, day, *, following=False):
        local = date.fromisoformat(day) + timedelta(days=int(following))
        return datetime.combine(local, time.min, ZoneInfo(self.timezone)).astimezone(UTC)


def _kind(filename, mime):
    extension = filename.rpartition(".")[2].lower()
    if extension in {"xlsx", "xls", "xlsb", "xlsm", "ods", "csv", "tsv"}:
        return "spreadsheet"
    if extension in {"jpg", "jpeg", "png", "gif", "webp", "svg", "avif", "heic", "bmp", "tiff", "tif"}:
        return "image"
    if extension in {"pdf", "doc", "docx", "odt", "rtf", "ppt", "pptx", "odp", "txt", "md"}:
        return "document"
    if "spreadsheet" in mime or mime in {"application/vnd.ms-excel", "text/csv"}:
        return "spreadsheet"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("text/") or mime in {"application/pdf", "application/msword"}:
        return "document"
    return "other"


def _candidates(query, sqlite):
    metadata = Email.attachments_metadata
    kind = func.json_type(metadata) if sqlite else func.json_typeof(metadata)
    stmt = select(Email.id, metadata, Email.raw_archive_path).where(
        Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None),
        func.json_array_length(case((kind == "array", metadata))) > 0,
    )
    if query.archive_ids:
        stmt = stmt.where(Email.id.in_(query.archive_ids))
    if query.sender:
        stmt = stmt.where(_contains(Email.sender, query.sender, sqlite))
    if query.folder:
        stmt = stmt.where(or_(*(select(1).where(model.email_id == Email.id, model.folder == query.folder).exists()
                                for model in (ArchivedFolderMembership, EmailMailbox))))
    if query.start:
        stmt = stmt.where(Email.received_at >= query.midnight(query.start))
    if query.end:
        stmt = stmt.where(Email.received_at < query.midnight(query.end, following=True))
    return stmt.order_by(Email.received_at.desc(), Email.id.desc())


def _matches(metadata, query, needle):
    # _decoded_parts preserves attachment_parts slots, including inline resources.
    # Enumerate before filtering so same-name attachments remain distinguishable.
    for index, entry in enumerate(metadata or []):
        if not isinstance(entry, dict) or not has_attachments([entry]):
            continue
        name = entry.get("filename")
        if not isinstance(name, str) or not 1 <= len(name) <= 4096 or needle not in name.casefold():
            continue
        kind = _kind(name, str(entry.get("content_type", "")).lower())
        if query.kind and kind != query.kind:
            continue
        size = entry.get("size")
        yield dict(part_id=index, filename=name, kind=kind,
                   size=size if type(size) is int and size >= 0 else None)


async def _page(query, request, db):
    # No bodies, filesystem access or per-message queries. Stream metadata and
    # resolve subject and folder only for the current page, never the whole archive.
    stmt = _candidates(query, db.get_bind().dialect.name == "sqlite")
    stream = await db.stream(stmt.execution_options(yield_per=64))
    page = []
    skip = query.offset
    needle = query.q.casefold()
    try:
        async for batch in stream.partitions():
            if await request.is_disconnected():
                break
            for email_id, metadata, path in batch:
                for match in _matches(metadata, query, needle):
                    if skip:
                        skip -= 1
                        continue
                    page.append(dict(id=email_id, source_ref=source_ref(email_id, path), **match))
                    if len(page) > PAGE_SIZE:
                        return page
    finally:
        await stream.close()
    return page


@router.post("")
async def library(query: LibraryQuery, request: Request, db: AsyncSession = Depends(get_db)):
    page = await _page(query, request, db)
    ids = {file["id"] for file in page[:PAGE_SIZE]}
    if not ids:
        return {"items": [], "more": False}
    locations, _ = await message_read_locations(db, ids, folder=query.folder or None)
    headers = await db.execute(select(
        Email.id, Email.sender, Email.received_at,
        func.substr(func.coalesce(EmailReaderHeaders.subject, Email.subject, ""), 1, 1000).label("subject"),
    ).outerjoin(EmailReaderHeaders, EmailReaderHeaders.email_id == Email.id)
      .where(Email.id.in_(ids), Email.archive_trashed_at.is_(None)))
    sources = {}
    for row in headers:
        if query.folder and row.id not in locations:
            continue
        stamp = row.received_at
        sources[row.id] = dict(sender=row.sender, subject=row.subject,
                               date=stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC),
                               folder=getattr(locations.get(row.id), "folder", None) or "")
    return {"items": [dict(file, **sources[file["id"]]) for file in page[:PAGE_SIZE] if file["id"] in sources],
            "more": len(page) > PAGE_SIZE}
