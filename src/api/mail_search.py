"""Authenticated message search for the panel's folder, archive and IMAP views."""
import asyncio
import base64
import hmac
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Literal

from anyio import to_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, case, func, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import agent_folders, search_conditions, workspace
from src.api.compose import require_owner_session
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, EmailReaderHeaders, get_db
from src.mail.imap_client import IMAPReaderMetadataUnavailable
from src.mail.agent_folders import folder_matches
from src.mail.archive_workspace import archived_read_state, archive_read_locations, message_read_locations, read_location_order
from src.mail.attachment_indicators import attachment_ids, has_attachments
from src.mail.archive_threads import HTML_CHARS, _html_text
from src.mail.imap_move import IMAPMoveError
from src.mail.imap_search import live_page
from src.mail.message_marks import owner_key

router = APIRouter(route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
HTML_PER_PAGE = 32
HTML_PAGE_CHARS = 2 * HTML_CHARS


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Literal["folder", "archive", "imap"]
    q: str = Field(max_length=256)
    conditions: search_conditions.Conditions | None = None
    source: Literal["archive", "imap"] | None = None
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    agent_folder_id: int | None = Field(default=None, gt=0, le=2_147_483_647)
    collection: Literal["active", "archived", "favorites", "important"] | None = None
    filter: Literal["all", "unread", "favorite", "important"] = "all"
    cursor: str | None = Field(default=None, max_length=2048)
    limit: int = Field(default=30, ge=1, le=50)

    @model_validator(mode="after")
    def valid_context(self):
        if any(ord(c) < 32 or ord(c) == 127 or 0xd800 <= ord(c) <= 0xdfff for c in self.q):
            raise ValueError("Invalid search text")
        self.q = self.q.strip()
        conditions = self.conditions
        if conditions and self.scope != "archive":
            raise ValueError("Hermes filters require archive search")
        if not self.q and not (conditions and (conditions.sender or conditions.period or conditions.clip)):
            raise ValueError("Missing query")
        selectors = sum(x is not None for x in (self.path, self.agent_folder_id, self.collection))
        if self.scope == "folder":
            if not self.source or selectors != 1 or (self.source == "imap" and not self.path and self.collection not in ("favorites", "important")):
                raise ValueError("Invalid folder")
        elif selectors or self.source:
            raise ValueError("Invalid scope")
        return self


def cursor_key(request):
    context = request.model_dump(exclude={"cursor", "limit"})
    if request.conditions is None:
        context.pop("conditions", None)  # Keep existing search cursors valid.
    elif request.conditions.window:
        context["start"] = request.conditions.window[0].isoformat()
    context["owner"] = owner_key()
    return hmac.digest(settings.secret_key.encode(), b"mail-search-v1:" + json.dumps(context, sort_keys=True).encode(), "sha256")


def encode_cursor(position, key):
    if position is None:
        return None
    data = json.dumps(position, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(hmac.digest(key, data, "sha256") + data).decode()


def decode_cursor(token, key):
    if token is None:
        return None
    try:
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        if hmac.compare_digest(raw[:32], hmac.digest(key, raw[32:], "sha256")):
            return json.loads(raw[32:])
    except (ValueError, UnicodeError):
        pass
    raise HTTPException(409, detail={"code": "search_changed"})


def _contains(column, term, sqlite):
    if sqlite:
        return func.unicode_casefold(column).contains(term.casefold(), autoescape=True)
    return column.icontains(term, autoescape=True)


def archive_match(db, query):
    if not query:
        return literal(True), literal(False)
    sqlite = db.get_bind().dialect.name == "sqlite"

    def contains(column, term=query):
        return _contains(column, term, sqlite)

    def address_matches(column):
        values = (func.json_each(column) if sqlite else func.json_array_elements_text(column)).table_valued("value")
        return select(1).select_from(values).where(contains(values.c.value)).exists()

    direct = or_(*(contains(col) for col in (Email.subject, EmailReaderHeaders.subject, Email.sender, Email.body_text)),
                 *(address_matches(col) for col in (Email.recipients, EmailReaderHeaders.to_addresses, EmailReaderHeaders.cc_addresses)))
    # A visible word can span inline tags or contain decoded character references.
    # Only rule out HTML documents that lack both the initial character and an entity.
    html = and_(func.nullif(Email.body_text, "").is_(None), Email.body_html.is_not(None),
                or_(contains(Email.body_html, query[0]), Email.body_html.contains("&")))
    return direct, html


async def archive_page(db, req, position):
    retained, live = ArchivedFolderMembership, EmailMailbox
    if req.path:
        retained_seen = select(1).where(retained.email_id == Email.id, retained.folder == req.path, retained.is_read).exists()
        live_copy = select(1).where(live.email_id == Email.id, live.folder == req.path)
        read = or_(retained_seen, and_(live_copy.exists(), not_(live_copy.where(live.is_read.is_(False)).exists())))
        folder = literal(req.path)
    else:
        read = archived_read_state()
        loc = archive_read_locations(correlated=True).c
        folder = select(loc.folder).order_by(*read_location_order(loc)).limit(1).scalar_subquery()
    direct, html = archive_match(db, req.q)
    markup = case((direct, None), else_=func.substr(Email.body_html, 1, HTML_CHARS + 1))
    stmt = select(
        Email.id, Email.thread_id, Email.is_archived, Email.raw_archive_path, Email.received_at,
        func.coalesce(EmailReaderHeaders.subject, Email.subject).label("subject"), Email.sender,
        Email.recipients, EmailReaderHeaders.to_addresses, EmailReaderHeaders.cc_addresses, Email.is_favorite, Email.is_important,
        read.label("is_read"), func.substr(Email.body_text, 1, 200).label("preview"), folder.label("folder"),
        markup.label("markup"),
    ).outerjoin(EmailReaderHeaders, EmailReaderHeaders.email_id == Email.id).where(
        Email.archive_trashed_at.is_(None), or_(direct, html),
    )
    conditions = req.conditions
    if conditions:
        sqlite = db.get_bind().dialect.name == "sqlite"
        if conditions.sender:
            stmt = stmt.where(_contains(Email.sender, conditions.sender, sqlite))
        if conditions.window:
            start, end = conditions.window
            stmt = stmt.where(Email.received_at >= start, Email.received_at < end)
        if conditions.clip:
            # Exclude empty metadata in SQL before paging. Classify the
            # remaining rows exactly like the paperclip in the message list.
            metadata = Email.attachments_metadata
            kind = func.json_type(metadata) if sqlite else func.json_typeof(metadata)
            stmt = stmt.where(func.json_array_length(case((kind == "array", metadata))) > 0)
            stmt = stmt.add_columns(metadata)
    if req.path:
        stmt = stmt.where(or_(*(select(1).where(model.email_id == Email.id, model.folder == req.path).exists()
                               for model in (retained, live))))
    if req.collection in ("active", "archived"):
        stmt = stmt.where(Email.is_archived == (req.collection == "archived"))
    if req.collection == "favorites" or req.filter == "favorite":
        stmt = stmt.where(Email.is_favorite.is_(True))
    if req.collection == "important" or req.filter == "important":
        stmt = stmt.where(Email.is_important.is_(True))
    if req.filter == "unread":
        stmt = stmt.where(not_(read))
    visible = None
    individual = None
    if req.agent_folder_id is not None:
        folder = await agent_folders.find_folder(db, req.agent_folder_id)
        if folder.flatten_threads:
            individual = folder
            stmt = stmt.add_columns(Email.subject.label("filter_subject"))
            if any(rule["field"] == "text" for rule in folder.filters):
                stmt = stmt.add_columns(Email.body_text)
        else:
            groups, _ = await agent_folders.groups_for(db, folder.match, folder.filters)
            visible = {row.id for _, members in groups for row in members}
    if position:
        date, key = datetime.fromisoformat(position[0]), position[1]
        stmt = stmt.where(or_(Email.received_at < date, and_(Email.received_at == date, Email.id < key)))
    stmt = stmt.order_by(Email.received_at.desc(), Email.id.desc())
    scan_limit = max(req.limit + HTML_PER_PAGE, 128)
    rows = await db.stream(stmt.limit(scan_limit + 1).execution_options(yield_per=4))
    results = []
    after = None
    scanned = html_count = html_chars = 0
    partial = bool(position and position[2])
    try:
        async for row in rows:
            if scanned == scan_limit or len(results) == req.limit:
                return results, after, partial
            if row.markup and (html_count == HTML_PER_PAGE or html_count and html_chars + len(row.markup) > HTML_PAGE_CHARS):
                return results, after, partial
            scanned += 1
            after = [row.received_at.isoformat(), row.id, partial]
            if conditions and conditions.clip and not has_attachments(row.attachments_metadata):
                continue
            if visible is not None and row.id not in visible:
                continue
            if individual is not None:
                probe = SimpleNamespace(sender=row.sender, subject=row.filter_subject, recipients=row.recipients,
                                        body_text=getattr(row, "body_text", None))
                if not folder_matches(probe, individual.match, individual.filters):
                    continue
            preview = row.preview or ""
            if row.markup is not None:
                html_count += 1
                html_chars += len(row.markup)
                if len(row.markup) > HTML_CHARS:
                    partial = after[2] = True
                    continue
                text, status = await to_thread.run_sync(_html_text, row.markup, limiter=workspace._archive_reader_limit)
                if status != "html_text":
                    partial = after[2] = True
                    continue
                needle = req.q.casefold()
                index = text.casefold().find(needle)
                if index == -1:
                    continue
                preview = text[max(0, index - 60):index + 140]
            legacy = None if row.raw_archive_path else (f"thread-{row.thread_id}" if row.thread_id else f"email-{row.id}")
            results.append(dict(subject=row.subject or "", sender=row.sender, received_at=row.received_at,
                                preview=preview, folder=req.path or row.folder, archive_id=row.id,
                                uid_validity=None, uid=None, legacy_key=legacy, legacy_archived=row.is_archived,
                                to=row.to_addresses, cc=row.cc_addresses, unread=not row.is_read, is_favorite=row.is_favorite,
                                is_important=row.is_important))
    finally:
        await rows.close()
    return results, None, partial


@router.post("/search/interpret")
async def interpret_search(question: search_conditions.Question, request: Request,
                           response: Response) -> search_conditions.Proposal:
    from src.api.context_analysis import ask_context

    response.headers["Cache-Control"] = "private, no-store"
    answer = await ask_context(request, search_conditions.PROMPT, {"phrase": question.phrase})
    return search_conditions.proposal(answer)


@router.post("/search")
async def search_messages(req: Search, response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    key = cursor_key(req)
    position = decode_cursor(req.cursor, key)
    if req.scope == "imap" or req.source == "imap":
        if not settings.imap_enabled:
            raise HTTPException(503, detail={"code": "imap_search_unavailable"})
        try:
            async with asyncio.timeout(20), workspace.imap_session(timeout_seconds=None) as client:
                results, after, partial = await live_page(db, client, req, position)
        except (TimeoutError, IMAPReaderMetadataUnavailable, IMAPMoveError, ConnectionError) as exc:
            raise HTTPException(503, detail={"code": "imap_search_unavailable"}) from exc
    else:
        results, after, partial = await archive_page(db, req, position)
        ids = {item["archive_id"] for item in results}
        files = ids if req.conditions and req.conditions.clip else await attachment_ids(db, ids)
        for item in results:
            item["has_attachments"] = item["archive_id"] in files
    return {"results": results, "next_cursor": encode_cursor(after, key), "partial": partial}


@router.get("/search/message", response_model=workspace.FolderConversation)
async def search_message(
    request: Request, response: Response,
    email_id: int | None = Query(None, gt=0, le=2_147_483_647),
    path: str | None = Query(None, min_length=1, max_length=1024),
    uid_validity: int | None = Query(None, gt=0, le=4_294_967_295),
    uid: int | None = Query(None, gt=0, le=4_294_967_295),
    db: AsyncSession = Depends(get_db),
):
    """Read the search hit itself. Thread resolution is a separate user action."""
    response.headers["Cache-Control"] = "no-store"
    params = request.query_params
    if (len(params.multi_items()) != len(params) or set(params) - {"email_id", "path", "uid_validity", "uid"}
            or path and any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise HTTPException(422, detail={"code": "invalid_request"})
    if email_id is not None:
        if uid is not None or uid_validity is not None:
            raise HTTPException(422, detail={"code": "invalid_request"})
        locations, aliases = await message_read_locations(db, [email_id], folder=path)
        messages = await workspace.archived_messages(db, locations, aliases=aliases, chronological=True)
        if not messages:
            raise HTTPException(404, detail={"code": "message_unavailable"})
    else:
        if path is None or uid_validity is None or uid is None:
            raise HTTPException(422, detail={"code": "invalid_request"})
        if not settings.imap_enabled:
            raise HTTPException(503, detail={"code": "imap_search_unavailable"})
        location = {"folder": path, "uid_validity": uid_validity, "uid": uid}
        try:
            message = await workspace.read_live_card(location, workspace.reader_key(), db, request)
        except IMAPReaderMetadataUnavailable as exc:
            raise HTTPException(503, detail={"code": "imap_search_unavailable"}) from exc
        if not message.get("read_binding"):
            raise HTTPException(409, detail={"code": "search_changed"})
        messages = [message]
    return {"messages": messages, "partial": False}
