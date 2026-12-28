"""Workspace mail views and optional single-message server filing."""

import asyncio
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from email.errors import MessageError
from html import unescape
from typing import Annotated, Literal

from aioimaplib import AioImapException
from anyio import CapacityLimiter, WouldBlock, to_thread
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import case, func, or_, select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from typing_extensions import TypedDict

from src.config import settings
from src.api import workspace_move
from src.api.workspace_reader import (
    LiveCard, body_context, issue_body_selector, issue_read_selector, read_body_selector, reader_account_context, reader_key,
)
from src.mail import thread_move
from src.mail import conditional_threads as grouping
from src.mail.archive_workspace import archived_read_state, confirmed_sent_links, message_read_locations, workspace_archive
from src.mail.message_marks import account_key, load_marks, owner_key, task_version
from src.db.followup import MailPlan
from src.db import get_db
from src.db.models import Email, FollowUp
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox
from src.db.reader_models import EmailReaderHeaders
from src.mail.folder_browse import BODY_LIMIT, FOLDER_WINDOW, FolderHeader, ReaderBodyUnavailable, group_headers, normalize_subject
from src.mail.archive_threads import ArchiveIndexLimit, _html_text, resolve_archive_group
from src.mail.folders import MailboxFolder, is_move_target, move_source_state
from src.mail.physical_folders import local_folders, reconcile_folder_names
from src.db.archive_models import PhysicalArchiveFolder
from src.mail.html_preview import FormattedMail, ImageBudget, format_mail_html, inline_images
from src.mail.imap_client import IMAPClient, IMAPReaderMetadataUnavailable, IMAPReceiptOrderFallback, ReceiptHeaders
from src.mail.imap_move import IMAPMoveError, listed_mailbox, valid_uid
from src.mail.reader_headers import UNKNOWN_HEADERS, ReaderHeaders, read_archived_headers
from src.mail.live_attachments import bind_live_attachments
from src.mail.live_pdf import bind_live_pdf_previews
from src.mail.thread_browse import load_thread
from src.mail.thread_counts import count_live_threads, seed_thread_counts
from src.mail.thread_titles import live_reader_subject, stored_title_header, thread_subject
from src.mail.archive import archive_status
from src.mail.attachment_indicators import (
    attachment_ids, attachment_messages, has_attachments, live_attachment_uids, live_members,
)
from src.mail.archive_original import ArchiveOriginalResponse
from src.mail.archive_attachments import (
    ArchiveLimitExceeded,
    ArchiveUnavailable,
    attachment_disposition,
    attachment_parts,
    available_attachment,
    is_original_sha256,
    read_attachment,
    read_verified_original,
    stored_original,
)

router = APIRouter()
logger = logging.getLogger(__name__)
_archive_reader_limit = CapacityLimiter(2)
_count_refinement_limit = CapacityLimiter(1)
_unread_refinement_limit = CapacityLimiter(1)
_LAZY_READER_TIMEOUT_SECONDS = 20
_FIRST_READER_PEEK_SECONDS = 3
_ATTACHMENT_NOT_FOUND = "Archived attachment not found"
_ATTACHMENT_TOO_LARGE = "Archived attachment exceeds download limits"


class ThreadMarks(BaseModel):
    favorite_count: int = 0
    important_count: int = 0
    follow_up_counts: dict[str, int] = Field(default_factory=dict)
    has_draft: bool = False


class AttachmentMessage(BaseModel):
    archive_id: int | None = None
    folder: str | None = None
    uid: int | None = None
    sender: str
    received_at: datetime | None


class ConversationSummary(ThreadMarks):
    attachment_messages: list[AttachmentMessage] = Field(default_factory=list)
    key: str
    subject: str
    sender: str
    preview: str
    received_at: datetime
    message_count: int
    unread: bool


class ConversationPage(BaseModel):
    threads: list[ConversationSummary]
    has_more: bool


class MailboxLocation(TypedDict):
    folder: str
    uid_validity: int
    uid: int


class AttachmentDownload(TypedDict):
    part_id: int
    filename: str
    original_sha256: str


MoveFolderPath = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f\x7f]+$")]


class MoveSource(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    folder: MoveFolderPath
    uid_validity: int = Field(gt=0, le=4_294_967_295)
    uid: int = Field(gt=0, le=4_294_967_295)
    account_key: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")


class MovePreviewRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    anchor: MoveSource
    destination_folder: MoveFolderPath
    scope: Literal["thread", "message"] = "thread"


class ConversationMessage(BaseModel):
    has_archive_source: bool = False
    has_attachments: bool = False
    message_id: str | None = None
    is_favorite: bool = False
    is_important: bool = False
    read_sync_pending: bool = False
    id: int
    folder: str | None = None
    archive_folder_detached: bool = False
    follow_up: FollowUp | None = None
    follow_up_version: str | None = None
    sender: str
    subject: str | None = None
    thread_subject: str | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    received_at: datetime
    body_text: str
    formatted: FormattedMail | None
    attachments: list[str]
    attachment_downloads: list[AttachmentDownload] = Field(default_factory=list)
    unread: bool
    mailbox_locations: list[MailboxLocation]


class FolderEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    delimiter: str | None
    selectable: bool
    kind: str
    unread_count: int | None = 0
    imap_unread_count: int | None = None
    move_target: bool
    archive_move_target: bool = False
    folder_conflict: bool = False
    archive_only: bool = False
    archive_ready: bool = False
    archive_synced_at: datetime | None = None


class FolderCatalog(BaseModel):
    enabled: bool
    move_enabled: bool
    folders: list[FolderEntry]
    archive: "ArchiveStatus | None" = None
    archive_selection: Literal["selected", "deferred"] | None = None
    archive_provisional: bool = False
    unread_deferred: bool = False
    catalog_context: str | None = Field(default=None, description="Opaque account and catalog identity; not a capability.")
    reader_account_context: str | None = Field(default=None, description="Opaque reader account identity; not a capability.")


class ArchiveStatus(BaseModel):
    state: str
    folders_archived: int
    folders_total: int
    messages_archived: int
    last_scan_at: datetime | None = None
    errors: int


class FolderThread(ThreadMarks):
    attachment_messages: list[AttachmentMessage] = Field(default_factory=list)
    group_anchor_id: int | None = None
    unread_uid: int | None = None
    shown_uid: int | None = None
    uids: list[int]
    archive_ids: list[int] = Field(default_factory=list)
    unread_archive_ids: list[int] | None = None
    archive_id: int | None = None
    subject: str
    sender: str
    received_at: datetime | None
    unread: bool
    search_text: str
    body_preview: str | None = None
    message_count: int | None = None
    message_count_partial: bool = False
    archive_revision: str | None = None


class RepresentativeFolderThread(FolderThread):
    read_binding: str | None = None
    representative_uid: int
    body_binding: str
    body_context: str


FolderOrder = Literal["received", "server"]
FolderCounts = Literal["deferred", "full"]


class FolderThreads(BaseModel):
    grouping_applied: bool | None = None
    uid_validity: int
    total: int
    scanned: int
    threads: list[RepresentativeFolderThread | FolderThread]
    has_more: bool
    archived: bool = False
    order_mode: FolderOrder = "received"
    counts_deferred: bool = False
    counts_context: str | None = Field(default=None, description="Opaque live account/folder identity; not a capability.")


class BoundFolderThreads(FolderThreads):
    account_key: str


class LiveAttachmentRow(TypedDict):
    binding: str
    display_index: int
    part_id: int
    filename: str
    original_sha256: str


class LiveAttachmentFields(BaseModel):
    attachments: list[str]
    live_attachments: list[LiveAttachmentRow] = Field(default_factory=list)
    manifest_binding: str | None = None
    attachment_context: str | None = Field(default=None, description="Opaque live attachment identity; not a capability.")
    attachment_location: MailboxLocation | None = None
    attachment_expires_at: int | None = Field(default=None, description="Earliest live binding expiry, in Unix seconds.")
    attachment_server_time: int | None = Field(default=None, description="Server time sampled after issuance, in Unix seconds.")


class FolderMessage(LiveAttachmentFields):
    has_attachments: bool = False
    message_id: str | None = None
    is_favorite: bool = False
    is_important: bool = False
    read_sync_pending: bool = False
    read_binding: str | None = None
    uid: int | None
    follow_up: FollowUp | None = None
    follow_up_version: str | None = None
    sender: str
    subject: str | None = None
    to: list[str] | None = None
    cc: list[str] | None = None
    received_at: datetime | None
    sent_at: datetime | None
    body_text: str
    formatted: FormattedMail | None
    attachment_downloads: list[AttachmentDownload] = Field(default_factory=list)
    truncated: bool
    pdf_previews: list[LiveAttachmentRow] = Field(default_factory=list)
    unread: bool
    folder: str | None
    archive_id: int | None = None
    original_available: bool = False
    mailbox_locations: list[MailboxLocation] = Field(default_factory=list)
    observed_location: MailboxLocation | None = None
    move_anchor: MoveSource | None = None
    image_email_id: int | None = None
    image_identity_unavailable: bool = False
    body_binding: str | None = None
    body_context: str | None = None


class FolderConversation(ThreadMarks):
    messages: list[FolderMessage]
    partial: bool
    thread_subject: str | None = None
    archive_revision: str | None = None


class RuleConversation(FolderConversation):
    page_order: grouping.PageOrder | None = None
    next_cursor: str | None = None
    message_count: int | None = None


@asynccontextmanager
async def imap_session(*, timeout_seconds: float | None = 20):
    client = IMAPClient(settings.imap_host, settings.imap_port, settings.imap_user, settings.imap_password)
    cancelled = False
    try:
        async with asyncio.timeout(timeout_seconds):
            await client.connect(select_mailbox=False)
            yield client
    except asyncio.CancelledError:
        cancelled = True
        raise
    except (OSError, AioImapException) as exc:
        logger.warning("Could not read IMAP folder data (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="IMAP folder data is unavailable") from exc
    finally:
        # A shared reader deadline or external cancellation cannot wait for
        # another LOGOUT round trip on an interrupted session.
        if cancelled and timeout_seconds is None:
            await client.disconnect(logout=False)
        else:
            await client.disconnect()


def find_server_folder(folders: list[MailboxFolder], path: str) -> MailboxFolder:
    for folder in folders:
        if folder.path == path and folder.selectable:
            return folder
    raise HTTPException(status_code=404, detail="Selectable IMAP folder not found")


async def open_server_folder(client: IMAPClient, folder: MailboxFolder) -> tuple[int, int]:
    try:
        return await client.examine_folder(folder)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Selectable IMAP folder not found") from exc


def _receipt_key(row):
    # SQLite can return a naive UTC value for the archived timestamp.
    stamp = row.received_at
    if stamp is not None and stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp is not None, stamp, row.uid or 0


async def archived_groups(db, path):
    rows = (await db.execute(select(
        EmailMailbox.folder, EmailMailbox.uid, EmailMailbox.uid_validity,
        or_(EmailMailbox.is_read, func.coalesce(ArchivedFolderMembership.is_read, False)).label("is_read"),
        Email.id, Email.subject, Email.sender, Email.received_at, Email.message_id,
        Email.imap_identifiers,
    ).select_from(EmailMailbox).join(Email, Email.id == EmailMailbox.email_id).outerjoin(
        ArchivedFolderMembership, (ArchivedFolderMembership.email_id == EmailMailbox.email_id)
        & (ArchivedFolderMembership.folder == EmailMailbox.folder),
    ).where(Email.archive_trashed_at.is_(None)).order_by(
        (EmailMailbox.folder == path).desc(), EmailMailbox.uid_validity.desc(), EmailMailbox.uid.desc(),
    ))).all()
    local = [row for row in rows if row.folder == path]
    validity = local[0].uid_validity if local else None
    local = [row for row in local if row.uid_validity == validity]
    if not local:
        return None, []
    by_email = {}
    for row in rows:
        if row.folder == path and row.uid_validity == validity:
            by_email[row.id] = row
        else:
            by_email.setdefault(row.id, row)
    by_cargo = MailboxFolder(path, "/", True).by_cargo or MailboxFolder(path, ".", True).by_cargo
    local_by_id = {row.id: row for row in reversed(local)}
    links = await confirmed_sent_links(db, rows)
    return validity, group_archive(by_email, local_by_id, by_cargo, anchor_key=_receipt_key, sent_links=links)


def group_archive(by_email, anchors_by_id, by_cargo=False, anchor_key=lambda row: row.uid, *, sent_links=()):
    """Group the whole archive, then keep branches that contain an anchor message.

    Every archived message carries its full References chain, so a branch is
    resolved across all IMAP folders and only then filtered by its anchors.
    """
    headers = [FolderHeader(row.id, row.subject or "(Без темы)", row.sender, row.received_at,
                            not row.is_read, row.message_id, tuple(row.imap_identifiers or ()))
               for row in by_email.values()]
    groups = []
    for group in group_headers(headers, by_cargo=by_cargo, sent_links=sent_links):
        members = [by_email[header.uid] for header in group]
        anchors = [anchors_by_id[row.id] for row in members if row.id in anchors_by_id]
        if anchors:
            groups.append((max(anchors, key=anchor_key), members))
    groups.sort(key=lambda group: anchor_key(group[0]), reverse=True)
    return groups


async def archive_for_read(db):
    if settings.app_setup_key.get_secret_value():
        # A first scan may still be running, or the owner may have deferred
        # it. Never fall through to a live mailbox just because the local
        # archive has no memberships yet. Explicit IMAP reads remain available.
        snapshot = await workspace_archive.for_read(db, allow_cold=True)
        if snapshot is None:
            raise HTTPException(503, detail="Archive folder index is unavailable")
    else:
        snapshot = await workspace_archive.for_read(db)
    if snapshot and snapshot.index is None:
        raise HTTPException(503, detail="Archive folder index exceeds its configured capacity")
    return snapshot


async def verified_imap_unread_counts(db, coverage):
    """Confirmed IMAP UID flags, including recent writes made since the scan."""
    counts = {path: marker.unread for path, marker in coverage.items()}
    changed = [(path, marker.validity) for path, marker in coverage.items() if not marker.digest]
    if changed:
        # A local read invalidates the scan digest. Only confirmed server flags
        # contribute here; an archive-only or pending read cannot decrement IMAP.
        counts.update(dict.fromkeys((path for path, _ in changed), 0))
        flags = select(EmailMailbox.folder, func.count()).where(
            tuple_(EmailMailbox.folder, EmailMailbox.uid_validity).in_(changed),
            EmailMailbox.is_read.is_(False),
        ).group_by(EmailMailbox.folder)
        counts.update((await db.execute(flags)).all())
        excluded = select(ExcludedMailbox.folder, func.count()).where(
            ExcludedMailbox.account == account_key(),
            tuple_(ExcludedMailbox.folder, ExcludedMailbox.uid_validity).in_(changed),
            ExcludedMailbox.is_read.is_(False),
        ).group_by(ExcludedMailbox.folder)
        for path, count in await db.execute(excluded):
            counts[path] += count
    for path, marker in coverage.items():
        counts[path] += marker.outside_unread
    return counts


@router.get("/folders", response_model=FolderCatalog, response_model_exclude_unset=True)
async def list_imap_folders(
    db: AsyncSession = Depends(get_db), unread: Literal["deferred", "full"] | None = None,
    archive_first: bool = False,
) -> FolderCatalog:
    """List folders, preserving legacy unread counts when the mode is omitted.

    Deferred mode skips STATUS. Explicit full mode is non-queuing (503
    `unread_busy` when occupied). In both explicit modes, null counts are not
    known zeroes. `unread_deferred` means a follow-up read may be useful.
    """
    explicit = unread is not None
    selective = settings.imap_enabled and bool(settings.app_setup_key.get_secret_value())
    local = await local_folders(db) if archive_first else []
    local_paths = {f.path for f in local}
    if not settings.imap_enabled and not local:
        return FolderCatalog(
            enabled=False, move_enabled=False, folders=[],
            **({"unread_deferred": False, "catalog_context": None, "reader_account_context": None} if explicit else {}),
        )
    with _refinement_slot(unread == "full", _unread_refinement_limit, "unread_busy"):
        account = _move_account_identity() if explicit else None
        reader_context = reader_account_context() if explicit else None
        snapshot = await archive_for_read(db) if archive_first else None
        if local and not settings.imap_enabled:
            snapshot = await workspace_archive.for_read(db, allow_cold=True)
        archive = None
        imap_unread = {}
        if snapshot and snapshot.index is not None:
            folders, move_enabled = snapshot.index.folders, snapshot.move_enabled
            unread_counts = {folder.path: snapshot.index.unread[folder.path] for folder in folders}
            if explicit and settings.imap_enabled:
                imap_unread = await verified_imap_unread_counts(db, snapshot.coverage)
            archive = ArchiveStatus(**archive_status, messages_archived=len(snapshot.index.locations))
            if selective and not settings.mail_sync_on_start:
                archive.state = "disabled"
        elif not settings.imap_enabled:
            folders, move_enabled, unread_counts = local, False, {}
        else:
            try:
                async with imap_session() as client:
                    if settings.imap_move_enabled:
                        move_enabled, folders = await client.discover_move_folders()
                    else:
                        move_enabled = False
                        folders = await client.list_folders()
                    unread_counts = {} if unread == "deferred" else await client.folder_unread_counts(folders)
                    imap_unread = unread_counts
                if local:
                    await reconcile_folder_names(db, folders)
                    if db.dirty:
                        await db.commit()
                        local = await local_folders(db)
            except HTTPException as exc:
                if not local or exc.status_code != 503:
                    raise
                snapshot = await workspace_archive.for_read(db, allow_cold=True)
                folders = snapshot.index.folders if snapshot and snapshot.index else local
                move_enabled, unread_counts = False, {}
            if settings.mail_sync_on_start:
                archived_messages = await db.scalar(select(func.count(func.distinct(EmailMailbox.email_id)))) or 0
                archive = ArchiveStatus(**archive_status, messages_archived=archived_messages)
    if reader_context is not None and reader_context != reader_account_context():
        raise HTTPException(status_code=503, detail="IMAP folder data is unavailable")
    supplemental = workspace_archive.pending_imap_folders(db) if snapshot and settings.imap_enabled and not selective else []
    new_live = {f.path for f in supplemental if not snapshot or f.path not in snapshot.coverage}
    combined = {f.path: f for f in folders}
    combined.update({f.path: f for f in supplemental})
    combined.update({f.path: f for f in local})
    entries = [
        FolderEntry(
            path=folder.path,
            delimiter=folder.delimiter,
            selectable=folder.selectable,
            kind=folder.kind,
            unread_count=unread_counts.get(folder.path, None if explicit else 0),
            **({"imap_unread_count": imap_unread.get(folder.path)} if explicit else {}),
            move_target=folder.path not in local_paths and move_enabled and (snapshot is None or folder.path in snapshot.coverage) and is_move_target(folder),
            **({"archive_move_target": not folder.folder_conflict, "archive_ready": True,
                "archive_only": not folder.folder_conflict, "folder_conflict": folder.folder_conflict}
               if folder.path in local_paths else {"archive_ready": False, "archive_only": False} if folder.path in new_live else
               {"archive_ready": True, "archive_synced_at": snapshot.synced_at,
                "archive_only": folder.path not in snapshot.coverage}
               if snapshot else {"archive_ready": False} if archive_first else {}),
        )
        for folder in combined.values()
    ]
    return FolderCatalog(
        enabled=True, move_enabled=move_enabled, folders=entries,
        **({"archive": archive} if archive else {}),
        **({"archive_selection": "selected" if settings.mail_sync_on_start else "deferred"} if selective else {}),
        **({"archive_provisional": True} if settings.imap_enabled and snapshot and not snapshot.coverage else {}),
        **({
            "unread_deferred": snapshot is None and unread == "deferred" and any(entry.selectable for entry in entries),
            "catalog_context": _catalog_context(account, move_enabled, entries),
            "reader_account_context": reader_context,
        } if account is not None else {}),
    )


class MoveRoute(APIRoute):
    """Expose a stable error code without echoing submitted mailbox data."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(status_code=422, detail={"code": "invalid_request"}) from exc

        return handle


def _move_account_identity() -> bytes:
    # The workspace always opens IMAP over TLS. JSON preserves tuple boundaries.
    identity = ["workspace-move-account-v1", settings.imap_host.casefold(), settings.imap_port, "tls", settings.imap_user]
    return json.dumps(identity, separators=(",", ":")).encode("ascii")


def _move_account_key() -> str:
    return hmac.digest(settings.secret_key.encode("utf-8"), _move_account_identity(), "sha256").hex()


def _catalog_context(account: bytes, move_enabled: bool, entries: list[FolderEntry]) -> str:
    # Bind structure and MOVE eligibility, but not presentation order, unread or archive progress.
    structure = [
        (entry.path, entry.delimiter, entry.selectable, entry.kind, entry.move_target)
        for entry in sorted(entries, key=lambda entry: entry.path)
    ]
    identity = b"workspace-folder-catalog-v1\0" + account + b"\0" + json.dumps([move_enabled, structure]).encode("ascii")
    return hmac.digest(settings.secret_key.encode("utf-8"), identity, "sha256").hex()


def _counts_context(path: str) -> str:
    identity = [
        "workspace-thread-counts-v1", settings.imap_host.casefold(), settings.imap_port, "tls",
        settings.imap_user, path,
    ]
    return hmac.digest(settings.secret_key.encode("utf-8"), json.dumps(identity).encode("ascii"), "sha256").hex()


@contextmanager
def _refinement_slot(refining: bool, limiter: CapacityLimiter, busy_code: str):
    if not refining:
        yield
        return
    try:
        limiter.acquire_nowait()
    except WouldBlock as exc:
        raise HTTPException(status_code=503, detail={"code": busy_code}) from exc
    try:
        yield
    finally:
        limiter.release()


def _require_moves():
    if not (settings.imap_enabled and settings.imap_move_enabled):
        raise HTTPException(status_code=403, detail={"code": "move_disabled"})


def _require_current_account(key):
    if not hmac.compare_digest(key, _move_account_key()):
        raise HTTPException(status_code=409, detail={"code": "account_changed"})


def _move_error(exc: IMAPMoveError):
    code = "outcome_unknown" if exc.code == "move_uncertain" else exc.code
    status = {
        "folder_unavailable": 404, "imap_unavailable": 503, "invalid_source_identity": 422,
        "same_folder": 422, "protected_destination": 403, "source_not_read_write": 403,
        "protected_source": 403,
    }.get(code, 409)
    return HTTPException(status_code=status, detail={"code": code})


async def move_imap_message():
    raise HTTPException(409, detail={"code": "preview_required"})


async def require_server_move_paths(db, paths):
    reserved = await db.scalar(select(PhysicalArchiveFolder.path).where(PhysicalArchiveFolder.path.in_(paths)).limit(1))
    if reserved is not None:
        raise HTTPException(409, detail={"code": "folder_name_conflict"})


async def preview_imap_move(request: MovePreviewRequest, db: AsyncSession = Depends(get_db)):
    _require_moves()
    anchor = request.anchor
    _require_current_account(anchor.account_key)
    await require_server_move_paths(db, {anchor.folder, request.destination_folder})
    with workspace_move.operation_slot() as (journal, generation):
        workspace_move.store.reserve_preview(generation)
        try:
            async with imap_session() as client:
                preview = (
                    thread_move.preview_message_move if request.scope == "message"
                    else thread_move.preview_thread_move
                )
                data = await preview(
                    client, anchor_folder=anchor.folder, anchor_uidvalidity=anchor.uid_validity,
                    anchor_uid=anchor.uid, destination_folder=request.destination_folder,
                )
        except IMAPMoveError as exc:
            raise _move_error(exc) from exc
        return workspace_move.store.issue(
            data, anchor.account_key, hashlib.sha256(_move_account_identity()).hexdigest(),
            request.destination_folder, journal, generation,
        )


async def confirm_imap_move(request: workspace_move.ConfirmRequest, http: Request, db: AsyncSession = Depends(get_db)):
    _require_moves()
    # Do not let a scan see both sides halfway through a confirmed live MOVE.
    with workspace_move.operation_slot() as (journal, generation):
        async with workspace_move.archive_move_slot():
            try:
                return await _confirm_imap_move(request, journal, generation, db)
            finally:
                wakeup = getattr(http.app.state, "archive_wakeup", None)
                if wakeup is not None:
                    wakeup.set()


async def _confirm_imap_move(request, journal, generation, db):
    selected = request.selected_row_ids
    plan = workspace_move.store.consume(request, _move_account_key(), journal, generation)
    await require_server_move_paths(db, {plan.destination_folder, *(plan.rows[key]["folder"] for key in selected)})
    deadline = asyncio.get_running_loop().time() + workspace_move.CONFIRM_SECONDS
    try:
        async with asyncio.timeout_at(deadline), imap_session() as client:
            await thread_move.preflight_thread_move(
                client, rows=[plan.rows[key] for key in selected], destination_folder=plan.destination_folder,
                destination_uidvalidity=plan.destination_uidvalidity,
            )
    except IMAPMoveError as exc:
        raise _move_error(exc) from exc
    except TimeoutError as exc:
        raise HTTPException(503, detail={"code": "preflight_timeout"}) from exc
    workspace_archive.invalidate()
    try:
        return await workspace_move.execute_selection(client, plan, selected, journal, deadline)
    finally:
        workspace_archive.invalidate()


router.add_api_route("/folders/move", move_imap_message, methods=["POST"], route_class_override=MoveRoute)
router.add_api_route("/folders/move/preview", preview_imap_move, methods=["POST"], route_class_override=MoveRoute)
router.add_api_route("/folders/move/confirm", confirm_imap_move, methods=["POST"], route_class_override=MoveRoute)


@router.get("/folders/threads", response_model=BoundFolderThreads | FolderThreads)
async def list_imap_threads(
    path: str = Query(min_length=1, max_length=1024),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default="", max_length=200),
    live_only: bool = False,
    db: AsyncSession = Depends(get_db),
    order_mode: FolderOrder = "received",
    counts: FolderCounts | None = None,
    representative: Literal["body"] | None = None,
    response: Response = None,
    archive_first: bool = False,
    favorites_only: bool = False,
    important_only: bool = False,
    unread_only: bool = False,
    request: Request = None,
) -> FolderThreads:
    """List a folder page. Omitting counts keeps the foreground full-count behavior.

    An explicit `counts=full` live refinement is optional and limited to one
    in flight per worker. A busy worker returns 503 (`counts_busy`) without
    waiting or opening IMAP; clients can keep showing the deferred page.
    `representative=body` can add a read-only selector to verified live rows.
    """
    local_archive = await db.get(PhysicalArchiveFolder, path) if archive_first or not settings.imap_enabled else None
    if local_archive and live_only and not local_archive.folder_conflict:
        raise HTTPException(404, detail="Archive-only folder")
    if live_only:
        local_archive = None
    if not settings.imap_enabled and not local_archive:
        raise HTTPException(status_code=503, detail="IMAP is disabled")
    owner = request is not None and getattr(request.state, "panel_cookie_authenticated", False)
    thread_config = await grouping.setting(db, path=path) if archive_first or owner and live_only else None
    custom = grouping.has_custom_view(thread_config)
    if favorites_only and important_only:
        raise HTTPException(422, detail="Choose a single mark filter")
    marked_only = favorites_only or important_only
    use_archive = settings.mail_sync_on_start or (archive_first and bool(settings.app_setup_key.get_secret_value()))
    if not local_archive and marked_only and (live_only or not use_archive):
        from src.api.mail_marks import annotate_favorite_page, favorite_rows
        rows = await favorite_rows(db, owner=owner, path=path, live=True, query=q, important=important_only)
        async with imap_session() as client:
            folder = find_server_folder(await client.list_folders(), path)
            epoch, _ = await client.examine_reader_folder(folder)
            rows = [r for r in rows if r["uid_validity"] == epoch and (not unread_only or r["unread"])]
            page = rows[offset:offset + FOLDER_WINDOW]
            pending_files = await live_attachment_uids(client, {r["uid"] for r in page if r["anchor_id"] is None})
        await annotate_favorite_page(db, page)
        for row in page:
            if row["anchor_id"] is None and row["uid"] in pending_files:
                row["attachment_messages"] = [{k: row[k] for k in ("uid", "folder", "sender", "received_at")}]
        return FolderThreads(uid_validity=epoch, grouping_applied=False if custom else None,
                            total=len(rows), scanned=len(page), has_more=offset + len(page) < len(rows),
                            threads=[FolderThread(**row, uids=[row["uid"]]) for row in page])
    if (use_archive or local_archive) and not live_only and (archive_first or order_mode == "received"):
        snapshot = await archive_for_read(db) if archive_first else None
        if (local_archive or custom or (marked_only or unread_only) and archive_first) and not snapshot:
            snapshot = await workspace_archive.for_read(db, allow_cold=True)
            if not snapshot or snapshot.index is None:
                raise HTTPException(503, detail="Archive folder index is unavailable")
        validity = None
        previews = {}
        rule_view = None
        marks = await load_marks(db, owner=owner) if owner or marked_only else None
        selected_ids = (marks.important if important_only else marks.favorites) if marked_only else None
        if snapshot:
            if (custom and path not in snapshot.index.by_folder and
                    any(f.path == path for f in workspace_archive.pending_imap_folders(db))):
                return FolderThreads(uid_validity=0, total=0, scanned=0, has_more=False, archived=True,
                                     grouping_applied=True, threads=[])
            folder = find_server_folder(snapshot.index.folders, path)
            validity = snapshot.coverage[path].validity if path in snapshot.coverage else 0
            rule_view = await grouping.physical_view(db, snapshot.index, folder, thread_config)
            if rule_view:
                total, page = rule_page(snapshot.index, folder, rule_view, normalize_subject(q), offset,
                                        selected_ids, unread_only=unread_only)
            else:
                total, page = snapshot.index.page(folder, normalize_subject(q), offset,
                                                  **({"favorites": selected_ids} if marked_only else {}),
                                                  **({"unread_only": True} if unread_only else {}))
            stable_anchors = {}
            # A snoozed item can remain in the full conversation. Keep the
            # original stable group key and display another local letter.
            sleeping = set()
            if owner and not q and not marked_only and page:
                sleeping = set(await db.scalars(select(MailPlan.email_id).where(
                    MailPlan.owner == owner_key(), MailPlan.until > datetime.now(timezone.utc),
                    MailPlan.email_id.is_not(None))))
            if unread_only or sleeping:
                selected_page = []
                for anchor, members in page:
                    shown = anchor
                    if unread_only or anchor.id in sleeping:
                        local = [m for m in members if m.folder == path and (not unread_only or not m.is_read)]
                        awake = [m for m in local if m.id not in sleeping]
                        shown = max(awake or local or [anchor], key=_receipt_key)
                    if unread_only or shown.id != anchor.id:
                        stable_anchors[shown.id] = anchor.id
                    selected_page.append((shown, members))
                page = selected_page
            if page:
                rows = await db.execute(select(
                    Email.id, func.substr(Email.body_text, 1, 180).label("preview"),
                ).where(Email.id.in_([row.id for row, _ in page]), Email.archive_trashed_at.is_(None)))
                for row in rows:
                    if row.preview:
                        previews[row.id] = " ".join(row.preview.split())
        elif not archive_first:
            validity, groups = await archived_groups(db, path)
            if marked_only:
                groups = [(a, group) for a, group in groups if any(m.id in selected_ids for m in group)]
            query = normalize_subject(q)
            if query:
                groups = [(anchor, members) for anchor, members in groups if any(
                    query in normalize_subject(row.subject or "") or query in row.sender.casefold()
                    for row in members
                )]
            if unread_only:
                groups = [(a, members) for a, members in groups if any(m.folder == path and not m.is_read for m in members)]
            page = groups[offset:offset + FOLDER_WINDOW]
            if unread_only:
                page = [(max((m for m in members if m.folder == path and not m.is_read), key=_receipt_key), members)
                        for _, members in page]
            total = len(groups)
        if validity is not None:
            files = await attachment_ids(db, (row.id for _, members in page for row in members))
            return FolderThreads(
                uid_validity=validity, total=total, scanned=len(page), archived=True, grouping_applied=bool(rule_view) if custom else None,
                has_more=offset + len(page) < total,
                threads=[FolderThread(
                    **(marks.summary(row.id for row in members) if marks else {}),
                    attachment_messages=attachment_messages(members, files),
                    uids=[anchor.uid] if anchor.uid is not None else [],
                    group_anchor_id=stable_anchors.get(anchor.id) if snapshot else None,
                    archive_id=anchor.id if snapshot else None,
                    archive_ids=[row.id for row in members if row.folder == path] if snapshot else [],
                    unread_archive_ids=[row.id for row in members if row.folder == path and not row.is_read] if snapshot else None,
                    subject=(rule_view.by_id[anchor.id].name if rule_view else None) or anchor.subject or "(Без темы)", sender=anchor.sender,
                    body_preview=previews.get(anchor.id) if snapshot else None,
                    received_at=anchor.received_at,
                    unread=any(row.folder == path and not row.is_read for row in members),
                    search_text=" ".join(f"{row.subject} {row.sender}" for row in members),
                    message_count=len(members),
                    message_count_partial=(grouping.branch_partial(snapshot.index, folder, rule_view.by_id[anchor.id])
                        if rule_view else snapshot.index.incomplete(folder, anchor.id) if snapshot else False),
                    archive_revision=(grouping.branch_revision(snapshot.index, folder, rule_view.by_id[anchor.id], thread_config.revision)
                        if rule_view else snapshot.index.revision(folder, anchor.id) if snapshot else None),
                ) for anchor, members in page],
            )
    if representative == "body" and response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    snapshot = workspace_archive.current(db)
    sleeping_live = set()
    if owner and not q:
        from src.db import EmailMailbox
        m = EmailMailbox
        asleep = (MailPlan.owner == owner_key(), MailPlan.until > datetime.now(timezone.utc))
        bound = select(m.uid_validity, m.uid).join(MailPlan, MailPlan.email_id == m.email_id).where(
            m.folder == path, *asleep)
        direct = select(MailPlan.epoch, MailPlan.uid).where(MailPlan.folder == path, *asleep)
        sleeping_live = set((await db.execute(bound.union_all(direct))).tuples())
    with _refinement_slot(counts == "full", _count_refinement_limit, "counts_busy"):
        result = await _list_live_imap_threads(
            path, offset, order_mode, counts, include_representative_body=representative == "body",
            indexed=snapshot.index.live_uids.get(path, {}) if snapshot else {},
            **({"sleeping": sleeping_live} if sleeping_live else {}),
            **({"unread_only": True} if unread_only else {}),
        )
    if (owner or snapshot) and result.threads:
        try:
            marks = await load_marks(db, owner=owner, live=True) if owner else None
            folder = next((f for f in snapshot.folders if f.path == path), None) if snapshot else None
            file_groups = []
            for row in result.threads:
                keys = {(path, result.uid_validity, uid) for uid in row.uids}
                if folder:
                    ids = set()
                    for _, epoch, uid in keys:
                        known = snapshot.index.live_uids.get(path, {}).get(uid)
                        if known and known.uid_validity == epoch:
                            ids.update(snapshot.index.groups[folder.by_cargo][known.id])
                    keys.update(ids)
                    # The archive also retains messages after IMAP deletion.
                    # Only use members which still have live mailbox locations.
                    members = list(live_members(snapshot.index, path, sorted(ids)))
                    file_groups.append((row, members))
                if marks:
                    for field, value in marks.summary(keys).items():
                        setattr(row, field, value)
            files = await attachment_ids(db, (m.id for _, members in file_groups for m in members))
            for row, members in file_groups:
                row.attachment_messages.extend(AttachmentMessage(**m) for m in attachment_messages(members, files))
        except (SQLAlchemyError, OSError) as exc:
            await _mailbox_lookup_failed(db, exc)
    if custom:
        result.grouping_applied = False
    return result


def rule_page(index, folder, view, query, offset, favorites, *, unread_only=False):
    unread = {r.id for r in index.by_folder.get(folder.path, {}).values() if not r.is_read} if unread_only else None
    def matches(branch):
        if unread is not None and unread.isdisjoint(branch.ids):
            return False
        if favorites is not None and favorites.isdisjoint(branch.ids):
            return False
        if not query or query in normalize_subject(branch.name or ""):
            return True
        return any(query in normalize_subject(index.title_headers[i].subject) or
                   query in index.title_headers[i].sender.casefold() for i in branch.ids)
    branches = [b for b in view.ordered if matches(b)]
    return len(branches), [(index.by_folder[folder.path][b.anchor], index.members(folder.path, b.ids))
                           for b in branches[offset:offset + FOLDER_WINDOW]]


async def _list_live_imap_threads(
    path: str, offset: int, order_mode: FolderOrder, counts: FolderCounts | None,
    *, indexed, include_representative_body: bool = False, unread_only: bool = False, sleeping=frozenset(),
) -> FolderThreads:
    account_key = None
    # Capture the same configuration used to open the live session below.
    counts_context = _counts_context(path) if counts is not None else None
    body_key = reader_key() if include_representative_body else None
    async with imap_session() as client:
        wire = None
        if body_key is not None:
            supported, folders, wire = await client.list_folders_with_reader_identity(
                path, discover_move=settings.imap_move_enabled,
            )
            if supported:
                account_key = _move_account_key()
        elif settings.imap_move_enabled:
            supported, folders = await client.discover_move_folders()
            if supported:
                account_key = _move_account_key()
        else:
            folders = await client.list_folders()
        folder = find_server_folder(folders, path)
        exact_wire = wire is not None and folder.wire_name == wire
        if exact_wire:
            validity, total = await client.examine_folder_with_reader_identity(folder)
        else:
            validity, total = await open_server_folder(client, folder)
        discarded = 0
        targets = set()
        if unread_only:
            windows, targets, result_total, order_mode = await client.unread_source_windows(total, offset, order_mode)
            headers = [h for window in windows for h in window]
            groups = [group for window in windows for group in group_headers(window, by_cargo=folder.by_cargo)
                      if any(h.uid in targets for h in group)]
            scanned = len(targets)
        else:
            if order_mode == "received":
                try:
                    headers = await client.browse_received_headers(total, offset)
                except IMAPReceiptOrderFallback as exc:
                    order_mode = "server"
                    discarded = exc.scanned
            if order_mode == "server":
                headers = await client.browse_server_headers(total, offset)
            groups = group_headers(headers, by_cargo=folder.by_cargo)
            scanned, result_total = len(headers), total
        files = await live_attachment_uids(client, {
            item.uid for group in groups for item in group
            if item.uid not in indexed or indexed[item.uid].uid_validity != validity
        })
        if counts == "deferred":
            thread_counts = seed_thread_counts(folder, groups)
        else:
            complete = headers.complete if isinstance(headers, ReceiptHeaders) else None
            other_uids = headers.other_uids if isinstance(headers, ReceiptHeaders) else None
            if complete is None and len(headers) == total:
                complete = headers
            sequence_offset = offset if order_mode == "server" and not unread_only else None
            thread_counts = await count_live_threads(
                client, folder, folders, validity, total, headers, sequence_offset, groups,
                complete_source=complete, source_other_uids=other_uids, discarded_headers=discarded,
            )
        # Include subsequent evidence from full count enrichment: an EXAMINE
        # of the source may report a different epoch from that of these rows.
        if not exact_wire or not client.reader_page_identity_intact:
            body_key = None

    page_type = BoundFolderThreads if account_key else FolderThreads
    # Sort display rows without reordering their physical UID lists (also
    # used to open the thread and as drag-and-drop anchors).
    display_rows = [(group[-1], group, count) for group, count in zip(groups, thread_counts, strict=True)]
    if order_mode == "received":
        display_rows = [(max(group, key=_receipt_key), group, count) for _, group, count in display_rows]
        display_rows.sort(key=lambda row: _receipt_key(row[0]), reverse=True)
    if unread_only:
        key = _receipt_key if order_mode == "received" else lambda h: h.uid
        display_rows = [(max((h for h in group if h.uid in targets), key=key), group, count)
                        for _, group, count in display_rows]
        display_rows.sort(key=lambda row: key(row[0]), reverse=True)
    if body_key is not None and body_key != reader_key():
        body_key = None
    rows = []
    for representative, group, count in display_rows:
        if (validity, representative.uid) in sleeping:
            awake = [h for h in group if (validity, h.uid) not in sleeping and (not unread_only or h.uid in targets)]
            if awake:
                representative = max(awake, key=_receipt_key if order_mode == "received" else lambda h: h.uid)
        fields = dict(
            attachment_messages=[dict(uid=item.uid, folder=path, sender=item.sender, received_at=item.received_at)
                                 for item in group if item.uid in files],
            uids=[item.uid for item in group], subject=representative.subject, sender=representative.sender,
            received_at=representative.received_at, unread=any(item.unread for item in group),
            search_text=" ".join(f"{item.subject} {item.sender}" for item in group),
            message_count=count.total, message_count_partial=count.partial,
            unread_uid=representative.uid if unread_only else None, shown_uid=representative.uid,
        )
        if body_key is not None and valid_uid(representative.uid):
            card = LiveCard(folder, validity, representative.uid, move_allowed=False)
            binding = issue_body_selector(card, body_key)
            if binding is not None:
                rows.append(RepresentativeFolderThread(
                    **fields, representative_uid=card.uid, body_binding=binding, body_context=body_context(card, body_key),
                    read_binding=issue_read_selector(card),
                ))
                continue
        rows.append(FolderThread(**fields))
    return page_type(
        **({"account_key": account_key} if account_key else {}),
        uid_validity=validity, total=result_total, scanned=scanned, has_more=offset + scanned < result_total,
        order_mode=order_mode,
        counts_deferred=counts == "deferred" and any(count.partial for count in thread_counts),
        counts_context=counts_context,
        threads=rows,
    )


@router.get("/folders/messages", response_model=RuleConversation)
async def read_imap_messages(
    path: str = Query(min_length=1, max_length=1024),
    uid_validity: int = Query(gt=0, le=4_294_967_295),
    uids: str = Query(min_length=1, max_length=549, pattern=r"^[0-9]+(,[0-9]+)*$"),
    live_only: bool = False,
    db: AsyncSession = Depends(get_db),
    layout: Literal["eager", "lazy", "history"] = "eager",
    response: Response = None,
    archive_first: bool = False,
    request: Request = None,
    cursor: str | None = None,
    order: grouping.PageOrder = "newest",
):
    """History reads live headers only, without archive or eager body fallback."""
    if not settings.imap_enabled:
        raise HTTPException(status_code=503, detail="IMAP is disabled")
    parts = uids.split(",")
    if len(parts) > FOLDER_WINDOW or any(len(part) > 10 or not 0 < int(part) <= 4_294_967_295 for part in parts):
        raise HTTPException(status_code=422, detail="Invalid IMAP message UIDs")
    requested = {int(part) for part in parts}
    if layout != "eager" and response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    headers_only = layout == "history"
    verify_headers = layout != "eager"
    try:
        async with asyncio.timeout(_LAZY_READER_TIMEOUT_SECONDS if verify_headers else None):
            identity_unavailable = False
            if not headers_only and not live_only and archive_first and (
                settings.mail_sync_on_start or settings.app_setup_key.get_secret_value()
            ):
                snapshot = await archive_for_read(db)
                if snapshot:
                    if path not in snapshot.coverage:
                        raise HTTPException(409, detail="Read retained archive messages by archive ID")
                    folder = find_server_folder(snapshot.folders, path)
                    if uid_validity != snapshot.coverage[path].validity:
                        raise HTTPException(409, detail="IMAP folder changed; reload the folder")
                    config = await grouping.setting(db, path=path)
                    if grouping.has_custom_view(config):
                        sources = snapshot.index.live_uids.get(path, {})
                        if not requested.issubset(sources):
                            raise HTTPException(404, detail="IMAP messages not found")
                        view = await grouping.physical_view(db, snapshot.index, folder, config)
                        branches = {view.by_id[sources[uid].id].anchor for uid in requested}
                        if len(branches) != 1:
                            raise HTTPException(409, detail={"code":"grouping_changed"})
                        anchor = sources[next(iter(requested))].id if len(requested) == 1 else branches.pop()
                        return await indexed_conversation(db, snapshot.index, folder, anchor, cursor, order)
                    locations = snapshot.index.selected(folder, requested)
                    if not locations:
                        raise HTTPException(404, detail="IMAP messages not found")
                    revisions = {snapshot.index.revision(folder, i) for i in locations}
                    selected = snapshot.index.live_uids[path][next(iter(requested))].id if len(requested) == 1 else None
                    return {
                        "messages": await archived_messages(db, locations,
                            aliases=snapshot.index.aliases(locations), chronological=True, selected=selected,
                            sent_dates=snapshot.index.sent_dates),
                        "partial": any(snapshot.index.incomplete(folder, i) for i in locations),
                        "archive_revision": revisions.pop() if len(revisions) == 1 else None,
                        "thread_subject": thread_subject(snapshot.index.title_headers[i] for i in locations),
                    }
            if not headers_only and settings.mail_sync_on_start and not live_only and not archive_first:
                try:
                    conversation = await _read_archived_folder_messages(db, path, uid_validity, requested)
                except (SQLAlchemyError, OSError) as exc:
                    await _mailbox_lookup_failed(db, exc)
                    identity_unavailable = True
                else:
                    if conversation is not None:
                        return conversation
            try:
                messages, partial, subject = await _read_live_folder_messages(
                    path, uid_validity, requested, live_only, db, identity_unavailable, lazy=verify_headers,
                    shared_budget=verify_headers, headers_only=headers_only,
                )
            except IMAPReaderMetadataUnavailable as exc:
                if headers_only:
                    raise HTTPException(status_code=503, detail="IMAP thread headers are unavailable") from exc
                # Keep the original scope and remaining request time. Never
                # reuse a session interrupted during a bounded command.
                messages, partial, subject = await _read_live_folder_messages(
                    path, uid_validity, requested, live_only, db, identity_unavailable, lazy=False,
                    shared_budget=True,
                )
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="IMAP folder data is unavailable") from exc
    await _live_message_marks(db, messages, request)
    return {"messages": messages, "partial": partial, "thread_subject": subject}


async def _read_live_folder_messages(
    path: str, uid_validity: int, requested: set[int], live_only: bool, db: AsyncSession,
    identity_unavailable: bool, *, lazy: bool, shared_budget: bool, headers_only: bool = False,
):
    body_key = reader_key() if lazy else None
    move_account = None
    session = imap_session(timeout_seconds=None) if shared_budget else imap_session()
    async with session as client:
        if headers_only:
            supported, folders = await client.list_reader_folders(
                discover_move=live_only and settings.imap_move_enabled,
            )
            if supported:
                move_account = _move_account_key()
        elif live_only and settings.imap_move_enabled:
            supported, folders = await client.discover_move_folders()
            if supported:
                move_account = _move_account_key()
        else:
            folders = await client.list_folders()
        folder = find_server_folder(folders, path)
        epoch_revision = client.mailbox_epoch_revision if headers_only else None
        history_epochs = {path: uid_validity}
        active_history_folder: MailboxFolder | None = None

        def history_epoch_conflict(candidate: MailboxFolder) -> HTTPException:
            code = "source_epoch_changed" if candidate.path == path else "history_epoch_changed"
            return HTTPException(status_code=409, detail={"code": code})

        def ensure_history_epoch() -> None:
            if epoch_revision == client.mailbox_epoch_revision:
                return
            # An exact unexpected UIDVALIDITY can prove a change only if a
            # single, strictly selected mailbox was active for that revision.
            reported = client.unexpected_uid_validity_since(epoch_revision)
            if active_history_folder is not None and reported is not None:
                if history_epochs[active_history_folder.path] != reported:
                    raise history_epoch_conflict(active_history_folder)
            raise IMAPReaderMetadataUnavailable("Reader epoch changed during discovery")

        async def examine_history(candidate: MailboxFolder) -> tuple[int, int]:
            nonlocal active_history_folder
            ensure_history_epoch()
            try:
                candidate = listed_mailbox(folders, candidate.path)
            except IMAPMoveError as exc:
                raise IMAPReaderMetadataUnavailable("Reader mailbox is ambiguous") from exc
            active_history_folder = None
            validity, count = await client.examine_reader_folder(candidate)
            ensure_history_epoch()
            if history_epochs.setdefault(candidate.path, validity) != validity:
                raise history_epoch_conflict(candidate)
            active_history_folder = candidate
            return validity, count

        if headers_only:
            validity, count = await examine_history(folder)
            if not count:
                raise HTTPException(status_code=404, detail="IMAP messages not found")
        else:
            validity, _ = await client.examine_reader_folder(folder) if lazy else await open_server_folder(client, folder)
            if validity != uid_validity:
                raise HTTPException(status_code=409, detail="IMAP folder changed; reload the folder")
        async def annotated_messages(uids):
            fetch_batch = client.browse_reader_headers if lazy else client.browse_folder_messages
            rows = await fetch_batch(uids)
            needs_structure = {row["uid"] for row in rows
                               if lazy or (row.get("truncated") and not row.get("has_attachments"))}
            files = await live_attachment_uids(client, needs_structure)
            for row in rows:
                row["has_attachments"] = row.get("has_attachments", False) or row["uid"] in files
            return rows

        fetch = {"fetch_messages": annotated_messages}
        if lazy:
            fetch["examine_folder"] = examine_history if headers_only else client.examine_reader_folder
        try:
            messages, partial = await load_thread(client, folder, folders, requested, source_validity=validity, **fetch)
            subject = await live_reader_subject(
                client, folder, folders, messages, **({"examine_folder": examine_history} if headers_only else {}),
            )
        except IMAPReaderMetadataUnavailable:
            if headers_only:
                ensure_history_epoch()
            raise
        if headers_only:
            ensure_history_epoch()
        if messages and body_key is not None:
            await _prepare_lazy_cards(
                client, folders, messages, body_key, move_account is not None,
                hydrate_first=not headers_only and not partial,
            )
    if not messages:
        raise HTTPException(status_code=404, detail="IMAP messages not found")
    await _finish_live_messages(db, messages, folders, move_account, identity_unavailable, headers_only=headers_only,
                                image_budget=getattr(client, "image_budget", None))
    if headers_only and body_key != reader_key():
        raise IMAPReaderMetadataUnavailable("Reader account changed")
    return messages, partial, subject


async def _prepare_lazy_cards(
    client: IMAPClient, folders: list[MailboxFolder], messages: list[dict], body_key: bytes,
    allow_move: bool, *, hydrate_first: bool,
) -> None:
    # Never infer a pending card's physical identity from an image/DB alias.
    folders_by_path = {folder.path: folder for folder in folders if folder.selectable}
    cards = []
    for message in messages:
        location = message.get("observed_location")
        if not location or not valid_uid(location["uid_validity"]) or not valid_uid(location["uid"]):
            raise IMAPReaderMetadataUnavailable("Reader location unavailable")
        folder = folders_by_path.get(location["folder"])
        if folder is None:
            raise IMAPReaderMetadataUnavailable("Reader folder unavailable")
        cards.append(LiveCard(
            folder, location["uid_validity"], location["uid"],
            allow_move and move_source_state(folder) != "protected",
        ))
    for index, (card, message) in enumerate(zip(cards, messages, strict=True)):
        binding = issue_body_selector(card, body_key)
        if binding is None:
            raise IMAPReaderMetadataUnavailable("Cannot bind reader location")
        if index == 0 and hydrate_first:
            validity, count = await client.examine_reader_folder(card.folder)
            try:
                async with asyncio.timeout(_FIRST_READER_PEEK_SECONDS):
                    first = await client.peek_reader_message(card.uid) if validity == card.uid_validity and count else None
            except (TimeoutError, ReaderBodyUnavailable) as exc:
                raise IMAPReaderMetadataUnavailable("First card could not be presented") from exc
            if first is None or first["uid"] != card.uid:
                raise IMAPReaderMetadataUnavailable("First card no longer verified")
            messages[0] = {**card.present(first), "body_context": body_context(card, body_key),
                           "has_attachments": first.get("has_attachments") or message.get("has_attachments", False)}
            continue
        message.update(
            body_binding=binding, body_context=body_context(card, body_key),
            body_text="", formatted=None, attachments=[], truncated=False,
        )
    if body_key != reader_key():
        raise IMAPReaderMetadataUnavailable("Reader account changed")


@router.get("/folders/message-body", response_model=FolderMessage)
async def read_imap_message_body(
    response: Response,
    binding: Annotated[str | None, Header(alias="X-Mail-Body-Binding")] = None,
    db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    if not settings.imap_enabled:
        raise HTTPException(status_code=503, detail="IMAP is disabled")
    body_key = reader_key()
    card = read_body_selector(binding, body_key)
    if card is None:
        raise HTTPException(status_code=404, detail="Reader card is no longer available; reopen the conversation")
    response.headers["Cache-Control"] = "private, no-store"
    return await read_live_card(card, body_key, db, request)


async def read_live_card(selector: LiveCard | MailboxLocation, body_key: bytes, db: AsyncSession, request: Request):
    """Present one exact UID without fetching thread headers or setting Seen."""
    move_account = None
    folders = []
    async with imap_session() as client:
        if isinstance(selector, LiveCard):
            card = selector
        else:
            # Search supplies a display path, not a signed wire name. Verify
            # it against this same IMAP session before EXAMINE and BODY.PEEK.
            _, folders = await client.list_reader_folders(discover_move=False)
            try:
                folder = listed_mailbox(folders, selector["folder"])
            except IMAPMoveError as exc:
                raise HTTPException(404, detail={"code": "folder_unavailable"}) from exc
            card = LiveCard(folder, selector["uid_validity"], selector["uid"], False)
        if card.move_allowed and settings.imap_move_enabled:
            supported, folders = await client.discover_move_folders()
            if supported:
                # The original wire identity still selects the body. A fresh
                # capability/LIST result can restore MOVE only on that same folder.
                folders = [f for f in folders if (
                    f.path == card.folder.path and (f.wire_name or f.path.encode("utf-8")) == card.folder.wire_name
                )]
                move_account = _move_account_key()
        try:
            validity, count = await client.examine_reader_folder(card.folder)
        except IMAPReaderMetadataUnavailable as exc:
            raise HTTPException(status_code=409, detail="IMAP folder changed; reopen the conversation") from exc
        if validity != card.uid_validity:
            raise HTTPException(status_code=409, detail="IMAP folder changed; reopen the conversation")
        try:
            message = await client.peek_reader_message(card.uid) if count else None
        except ReaderBodyUnavailable as exc:
            raise HTTPException(
                status_code=422, detail="Reader body representation is unavailable",
                headers={"Cache-Control": "private, no-store"},
            ) from exc
        if (message is None or message["uid"] != card.uid or body_key != reader_key()
                or not isinstance(selector, LiveCard) and message.get("_deleted")):
            raise HTTPException(status_code=404, detail="Reader card is no longer available; reopen the conversation")
        if message.get("truncated") and not message.get("has_attachments"):
            message["has_attachments"] = card.uid in await live_attachment_uids(client, {card.uid})
    messages = [{**card.present(message), "body_context": body_context(card, body_key),
                 "read_binding": issue_read_selector(card)}]
    await _finish_live_messages(db, messages, folders, move_account, identity_unavailable=False)
    await _live_message_marks(db, messages, request)
    return messages[0]


async def _live_message_marks(db, messages, request):
    if request is None or not getattr(request.state, "panel_cookie_authenticated", False):
        return
    try:
        marks = await load_marks(db, live=True)
    except (SQLAlchemyError, OSError) as exc:
        await _mailbox_lookup_failed(db, exc)
        return
    for msg in messages:
        if loc := msg.get("observed_location"):
            key = _location_key(loc)
            key = marks.aliases.get(key, key)
            msg["is_favorite"] = key in marks.favorites
            msg["is_important"] = key in marks.important
            msg["follow_up"] = marks.tasks.get(key)


async def _finish_live_messages(
    db: AsyncSession, messages: list[dict], folders: list[MailboxFolder],
    move_account: str | None, identity_unavailable: bool, *, headers_only: bool = False,
    image_budget: ImageBudget | None = None,
) -> None:
    for message in messages:
        observed = message.get("observed_location")
        if not observed or "read_binding" in message:
            continue
        try:
            folder = listed_mailbox(folders, observed["folder"])
        except IMAPMoveError:
            continue
        card = LiveCard(folder, observed["uid_validity"], observed["uid"], False)
        message["read_binding"] = issue_read_selector(card)
    if move_account:
        source_paths = {item.path for item in folders if move_source_state(item) != "protected"}
        for message in messages:
            # Never derive a move source from the image/archival alias mapping.
            observed = message.get("observed_location")
            if observed is not None and observed["folder"] in source_paths:
                try:
                    message["move_anchor"] = MoveSource(**observed, account_key=move_account)
                except ValidationError:
                    pass  # The observed location may not be addressable by MOVE.
    if not identity_unavailable:
        try:
            await _resolve_live_image_identities(db, messages)
            if not headers_only:
                await _restore_live_images(db, messages, image_budget or ImageBudget())
        except (SQLAlchemyError, OSError) as exc:
            await _mailbox_lookup_failed(db, exc)
            identity_unavailable = True
    if identity_unavailable:
        for message in messages:
            message["image_identity_unavailable"] = True
    if not headers_only:
        bind_live_pdf_previews(messages)
        bind_live_attachments(messages)
    for message in messages:
        message.pop("_live_cid_html", None)
        message["subject"] = message.pop("reader_subject", message.get("subject"))


async def _read_archived_folder_messages(
    db: AsyncSession, path: str, uid_validity: int, requested: set[int],
) -> dict | None:
    validity, groups = await archived_groups(db, path)
    if not groups:
        return None
    if validity is not None and validity != uid_validity:
        raise HTTPException(status_code=409, detail="IMAP folder changed; reload the folder")
    target_ids = set((await db.scalars(select(EmailMailbox.email_id).where(
        EmailMailbox.folder == path, EmailMailbox.uid_validity == uid_validity, EmailMailbox.uid.in_(requested),
    ))).all())
    locations = {row.id: row for _, members in groups if any(row.id in target_ids for row in members) for row in members}
    if not locations:
        raise HTTPException(status_code=404, detail="IMAP messages not found")
    return {
        "messages": await archived_messages(db, locations),
        "partial": False,
        "thread_subject": thread_subject(map(stored_title_header, locations.values())),
    }


async def _mailbox_lookup_failed(db: AsyncSession, exc: Exception) -> None:
    logger.warning("Mailbox identity unavailable; showing live IMAP mail (%s)", type(exc).__name__)
    try:
        await db.rollback()
    except (SQLAlchemyError, OSError) as rollback_exc:
        logger.warning("Mailbox identity lookup rollback failed (%s)", type(rollback_exc).__name__)


def _location_key(location: MailboxLocation) -> tuple[str, int, int]:
    return location["folder"], location["uid_validity"], location["uid"]


async def _resolve_live_image_identities(db: AsyncSession, messages: list[dict]) -> None:
    # A matching location supplies aliases for image consent only, not an archived original.
    keys = {_location_key(location) for message in messages for location in message.get("mailbox_locations", [])}
    if not keys:
        return
    matched_ids = select(EmailMailbox.email_id).where(
        tuple_(EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid).in_(keys),
    )
    rows = await db.execute(select(
        EmailMailbox.email_id, EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid,
    ).where(EmailMailbox.email_id.in_(matched_ids)))
    ids_by_key: dict[tuple[str, int, int], int] = {}
    aliases: dict[int, list[MailboxLocation]] = {}
    for email_id, folder, uid_validity, uid in rows:
        ids_by_key[folder, uid_validity, uid] = email_id
        aliases.setdefault(email_id, []).append({"folder": folder, "uid_validity": uid_validity, "uid": uid})

    for message in messages:
        locations = {_location_key(location): location for location in message.get("mailbox_locations", [])}
        email_ids = {ids_by_key[key] for key in locations if key in ids_by_key}
        if len(email_ids) > 1:
            message["image_identity_unavailable"] = True
        elif email_ids:
            email_id = email_ids.pop()
            message["image_email_id"] = email_id
            extras = [
                location for location in sorted(aliases[email_id], key=_location_key)
                if _location_key(location) not in locations
            ]
            message["mailbox_locations"] = [*locations.values(), *extras]


def _verified_live_images(root, path, html, prefix, budget):
    size, digest = prefix
    try:
        original = read_verified_original(root, path, preview=True, observed_prefix=(size, BODY_LIMIT, digest))
        return format_mail_html(html, inline_images(original.message), budget=budget)
    except (ArchiveUnavailable, ArchiveLimitExceeded, MessageError, ValueError, TypeError, LookupError, AttributeError):
        return None


async def _restore_live_images(db, messages, budget):
    # Consent aliases are not proof of identity. Match the exact observed
    # location, the size and hash of its actual PEEK prefix, and the complete
    # content-addressed original. Only enrich images in the live HTML.
    pending = {
        _location_key(m["observed_location"]): m for m in messages
        if m.get("_live_cid_html") and m.get("_live_attachment_prefix") and m.get("observed_location")
        and m.get("image_email_id") and not m.get("image_identity_unavailable")
    }
    if not pending:
        return
    rows = await db.execute(select(
        EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid, Email.id, Email.raw_archive_path,
    ).join(Email, Email.id == EmailMailbox.email_id).where(
        tuple_(EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid).in_(pending),
        Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None),
    ))
    paths = {(folder, epoch, uid, email_id): path for folder, epoch, uid, email_id, path in rows}
    for location, message in pending.items():
        path = paths.get((*location, message["image_email_id"]))
        if path and budget.remaining:
            html, already_used = message["_live_cid_html"]
            replacement = ImageBudget(budget.remaining + already_used)
            restored = await to_thread.run_sync(
                _verified_live_images, settings.mail_storage_path, path, html,
                message["_live_attachment_prefix"], replacement, limiter=_archive_reader_limit,
            )
            if restored:
                budget.remaining = replacement.remaining
                message["formatted"] = restored


async def _mailbox_locations(db: AsyncSession, email_ids: list[int]) -> dict[int, list[MailboxLocation]]:
    if not email_ids:
        return {}
    rows = await db.execute(select(
        EmailMailbox.email_id, EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid,
    ).where(EmailMailbox.email_id.in_(email_ids)).order_by(
        EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid,
    ))
    by_email: dict[int, list[MailboxLocation]] = {}
    for email_id, folder, uid_validity, uid in rows:
        by_email.setdefault(email_id, []).append({"folder": folder, "uid_validity": uid_validity, "uid": uid})
    return by_email


def _structured_addresses(value) -> tuple[str, ...] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    return None


async def _reader_headers(db: AsyncSession, emails: Sequence[Email]) -> dict[int, ReaderHeaders]:
    archived = [(email.id, email.raw_archive_path) for email in emails if email.raw_archive_path is not None]
    result = {}
    if archived:
        originals = await asyncio.to_thread(
            read_archived_headers, settings.mail_storage_path, [path for _, path in archived],
        )
        result.update((email_id, headers) for (email_id, _), headers in zip(archived, originals, strict=True))

    # Only the structured rows written from original MIME can identify roles.
    # Never infer from Email.recipients or replace a broken original with a row.
    monitor_ids = [email.id for email in emails if email.raw_archive_path is None]
    for start in range(0, len(monitor_ids), 500):
        rows = await db.scalars(select(EmailReaderHeaders).where(
            EmailReaderHeaders.email_id.in_(monitor_ids[start:start + 500]),
        ))
        for row in rows:
            result[row.email_id] = ReaderHeaders(
                row.subject, _structured_addresses(row.to_addresses), _structured_addresses(row.cc_addresses),
            )
    return result


def _reader_fields(email: Email, headers: ReaderHeaders):
    return {
        "has_attachments": has_attachments(email.attachments_metadata),
        "message_id": headers.own_id or email.message_id,
        "subject": headers.subject if headers.subject is not None else email.subject,
        "to": list(headers.to_addresses) if headers.to_addresses is not None else None,
        "cc": list(headers.cc_addresses) if headers.cc_addresses is not None else None,
    }


def _archive_presentation(root, stored_path, metadata, body_html, budget):
    names = [item["filename"] for item in metadata or []
             if isinstance(item, dict) and isinstance(item.get("filename"), str)]
    downloads = []
    images = None
    # Only content-ID image references need MIME bytes. Plain HTML and remote images
    # are rendered solely from the archived body. Decode HTML character references
    # as the sanitizer does when examining an image URL.
    needs_preview = bool((not budget or budget.remaining) and body_html and "cid:" in unescape(body_html).lower())
    if stored_path and (metadata or needs_preview):
        try:
            original = read_verified_original(root, stored_path, preview=needs_preview)
        except (ArchiveUnavailable, ArchiveLimitExceeded):
            pass
        else:
            if metadata and original.within_download_limits:
                try:
                    parts = list(attachment_parts(original.message))
                    names = [item.filename for item in parts]
                    downloads = [
                        {"part_id": item.part_id, "filename": item.filename, "original_sha256": original.sha256}
                        for item in parts if available_attachment(item)
                    ]
                except (ArchiveLimitExceeded, RecursionError, ValueError, TypeError,
                        MessageError, LookupError, AttributeError):
                    pass
            if needs_preview:
                try:
                    images = inline_images(original.message)
                except (ValueError, TypeError, MessageError, LookupError, AttributeError):
                    pass
    try:
        formatted = format_mail_html(body_html, images, budget=budget)
    except (ValueError, TypeError, LookupError):
        formatted = None
    return names, downloads, formatted


def _mirror_presentation(root, path, metadata, _html, budget):
    # Older indices do not identify their MIME source. Never bind a stale
    # filename / part ordinal to a different original with the same mail ID.
    original = stored_original(root, path)
    if original and metadata and all(
        isinstance(m, dict) and m.get("original_sha256") == original.stem
        and isinstance(m.get("filename"), str) and "download_part_id" in m
        for m in metadata
    ):
        downloads = [
            {"part_id": m["download_part_id"], "filename": m["filename"], "original_sha256": original.stem}
            for m in metadata if type(m["download_part_id"]) is int and m["download_part_id"] >= 0
        ]
        return [m["filename"] for m in metadata], downloads, None
    return _archive_presentation(root, path, metadata, None, budget)


async def _present_email(email: Email, *, budget: ImageBudget | None = None, mirror=False):
    return await to_thread.run_sync(
        _mirror_presentation if mirror else _archive_presentation, settings.mail_storage_path, email.raw_archive_path,
        email.attachments_metadata, None if mirror else email.body_html, budget, limiter=_archive_reader_limit,
    )


async def archived_reader_content(email: Email, headers: ReaderHeaders, *, budget: ImageBudget | None = None, mirror=False):
    if mirror and not email.attachments_metadata:
        attachments, downloads, formatted = [], [], None
    elif mirror:
        attachments, downloads, formatted = await _present_email(email, budget=budget, mirror=True)
    else:
        attachments, downloads, formatted = await _present_email(email, budget=budget)
    body = email.body_text or ""
    truncated = False
    if mirror and not body.strip() and email.body_html:
        body, source = await asyncio.to_thread(_html_text, email.body_html)
        truncated = source == "html_unreadable"
    return {
        "archive_id": email.id, "sender": email.sender, "received_at": email.received_at,
        "body_text": body, "formatted": formatted, "truncated": truncated,
        "attachments": attachments, "attachment_downloads": downloads,
        "follow_up": email.follow_up, "is_favorite": email.is_favorite, "is_important": email.is_important,
        "follow_up_version": task_version(email),
        **_reader_fields(email, headers),
    }


def membership_read_states(email_ids):
    retained, live = ArchivedFolderMembership, EmailMailbox
    # A previous scan may still list the mailbox epoch while lacking a usable
    # UID. Never treat that case as a confirmed detached archive-only message.
    unread_copy = func.max(case((live.is_read.is_(False), 1), else_=0)) == 1
    missing_copy = retained.last_live_epoch.is_not(None) & (func.count(live.id) == 0)
    pending = retained.is_read.is_(True) & (unread_copy | missing_copy)
    return select(retained.email_id, retained.folder, pending.label("read_sync_pending")).outerjoin(
        live, (live.email_id == retained.email_id) & (live.folder == retained.folder),
    ).where(retained.email_id.in_(email_ids)).group_by(
        retained.email_id, retained.folder, retained.is_read, retained.last_live_epoch,
    )


async def archived_messages(db, locations, *, aliases=None, chronological=False, sent_dates=None, selected=None,
                            mirror=False) -> list[dict]:
    # Spend the response budget on the requested message, then newest mail.
    # Chronological display order is restored below after preparation.
    order = (Email.received_at.desc(), Email.id.desc())
    if selected and chronological:
        order = ((Email.id == selected).desc(), *order)
    emails = (await db.scalars(select(Email).where(Email.id.in_(locations), Email.archive_trashed_at.is_(None)).order_by(*order))).all()
    mailbox_locations = aliases if aliases is not None else await _mailbox_locations(db, [email.id for email in emails])
    originals = await asyncio.to_thread(lambda: {
        email.id for email in emails if stored_original(settings.mail_storage_path, email.raw_archive_path)
    })
    reader_headers = await _reader_headers(db, emails)
    if aliases is not None:
        pending = {(i, row.folder) for i, row in locations.items() if row.read_sync_pending}
    else:
        states = await db.execute(membership_read_states(locations))
        pending = {(r.email_id, r.folder) for r in states if r.read_sync_pending}
    messages = []
    budget = ImageBudget()
    for email in emails:
        mailbox = locations[email.id]
        headers = reader_headers.get(email.id, UNKNOWN_HEADERS)
        messages.append({
            **await archived_reader_content(email, headers, budget=budget, mirror=mirror),
            "uid": mailbox.uid,
            "sent_at": (headers.sent_at or (sent_dates or {}).get(email.id)) if chronological else email.received_at,
            "unread": not mailbox.is_read and (email.id, mailbox.folder) not in pending,
            "read_sync_pending": (email.id, mailbox.folder) in pending,
            "folder": mailbox.folder,
            "original_available": email.id in originals,
            "mailbox_locations": mailbox_locations.get(email.id, []),
        })
    if chronological:
        def date_key(item):
            stamp = item["sent_at"] or item["received_at"]
            return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc), item["archive_id"])
        messages.sort(key=date_key)
    return messages


@router.get("/archive/thread", response_model=RuleConversation)
async def read_archive_thread(
    email_id: int = Query(gt=0), path: str = Query(min_length=1, max_length=1024),
    db: AsyncSession = Depends(get_db), cursor: str | None = None, order: grouping.PageOrder = "newest",
    mirror: bool = False,
):
    snapshot = (await workspace_archive.for_read(db, allow_cold=True, require_committed=True)
                if mirror else await folder_archive_for_read(db, path))
    if snapshot is None or snapshot.index is None:
        raise HTTPException(503, detail="Archive folder index is unavailable")
    index = snapshot.index
    folder = find_server_folder(index.folders, path)
    if email_id not in index.by_folder.get(path, {}):
        raise HTTPException(404, detail="Archive message not found in folder")
    return await indexed_conversation(db, index, folder, email_id, cursor, order, mirror=mirror)


async def folder_archive_for_read(db, path):
    snapshot = await archive_for_read(db)
    if snapshot is None and (await grouping.setting(db, path=path) is not None or
                             await db.get(PhysicalArchiveFolder, path) is not None):
        snapshot = await workspace_archive.for_read(db, allow_cold=True)
    return snapshot


async def indexed_branch(db, index, folder, email_id):
    config = await grouping.setting(db, path=folder.path)
    view = await grouping.physical_view(db, index, folder, config)
    if view:
        branch = view.by_id.get(email_id)
        if branch is None:
            raise HTTPException(404, detail="Archive thread unavailable")
        return (branch.ids, grouping.branch_partial(index, folder, branch),
                grouping.branch_revision(index, folder, branch, config.revision), branch.name, config.revision)
    return (index.groups[folder.by_cargo][email_id], index.incomplete(folder, email_id),
            index.revision(folder, email_id), None, 0)


async def indexed_conversation(db, index, folder, email_id, cursor, order, *, mirror=False):
    ids, partial, version, name, revision = await indexed_branch(db, index, folder, email_id)
    size = len(ids)
    title = name or thread_subject(index.title_headers[i] for i in ids)
    after = None
    if name:
        try:
            ordered = sorted(ids, key=lambda i: grouping.date_key(index.sent_dates.get(i) or index.title_headers[i].received_at, i))
            ids, after = grouping.detail_page(ordered, email_id, cursor, revision, folder.path, order)
        except grouping.ChangedPage:
            raise HTTPException(409, detail={"code":"grouping_changed"})
    elif cursor:
        raise HTTPException(409, detail={"code":"grouping_changed"})
    locations = {row.id: row for row in index.members(folder.path, ids)}
    messages = await archived_messages(db, locations, aliases=index.aliases(ids), selected=email_id,
                                       chronological=True, sent_dates=index.sent_dates, mirror=mirror)
    return {
        "messages": grouping.page_messages(messages, ids) if name else messages,
        "partial": partial, "archive_revision": version, "thread_subject": title,
        "message_count": size if name else None, "next_cursor": after, "page_order": order if name else None,
    }


async def linked_thread_headers(db: AsyncSession, email_id: int):
    # Include stored originals even when their last IMAP location is gone.
    stored = select(
        Email.id, Email.subject, Email.sender, Email.received_at, Email.message_id, Email.imap_identifiers,
    ).where(Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None)).subquery()
    if await db.scalar(select(stored.c.id).where(stored.c.id == email_id)) is None:
        raise HTTPException(404, detail="Archive message unavailable")
    retained = ArchivedFolderMembership
    paths = (await db.scalars(select(retained.folder).where(retained.email_id == email_id))).all()
    try:
        return await resolve_archive_group(db, email_id, paths, stored.c)
    except LookupError:
        raise HTTPException(404, detail="Archive message unavailable")
    except ArchiveIndexLimit:
        raise HTTPException(503, detail="Archive thread exceeds reader capacity")


@router.get("/archive/linked-thread", response_model=FolderConversation)
async def read_linked_thread(
    email_id: int = Query(gt=0, le=2_147_483_647), db: AsyncSession = Depends(get_db),
    request: Request = None,
):
    headers, partial, revision = await linked_thread_headers(db, email_id)
    ids = [header.uid for header in headers]
    locations, aliases = await message_read_locations(db, ids)
    messages = await archived_messages(db, locations, aliases=aliases, chronological=True, selected=email_id)
    if not any(item["archive_id"] == email_id for item in messages):
        raise HTTPException(404, detail="Archive message unavailable")
    marks = await load_marks(db, owner=request is not None and getattr(request.state, "panel_cookie_authenticated", False))
    return {**marks.summary(ids), "messages": messages, "partial": partial, "thread_subject": thread_subject(headers),
            "archive_revision": revision}


@router.get("/archive/trash")
async def list_archive_trash(request: Request, offset: int = Query(default=0, ge=0), db: AsyncSession = Depends(get_db)):
    deleted = Email.archive_trashed_at.is_not(None)
    total = await db.scalar(select(func.count()).select_from(Email).where(deleted))
    fields = [Email.id, Email.subject, Email.sender, Email.received_at, Email.archive_trashed_at.label("trashed_at")]
    if getattr(request.state, "panel_cookie_authenticated", False):
        fields.append(func.substr(Email.body_text, 1, 200).label("preview"))
        fields.append(Email.attachments_metadata)
    page = (await db.execute(select(*fields).where(deleted).order_by(
        Email.archive_trashed_at.desc(), Email.id.desc(),
    ).offset(offset).limit(100))).all()
    folders = {}
    if page:
        memberships = await db.execute(select(
            ArchivedFolderMembership.email_id, ArchivedFolderMembership.folder,
        ).where(ArchivedFolderMembership.email_id.in_([r.id for r in page])).order_by(ArchivedFolderMembership.folder))
        for email_id, folder in memberships:
            folders.setdefault(email_id, []).append(folder)
    emails = []
    for row in page:
        item = dict(row._mapping, folders=folders.get(row.id, []))
        if "attachments_metadata" in item:
            item["has_attachments"] = has_attachments(item.pop("attachments_metadata"))
        emails.append(item)
    return {"total": total, "emails": emails}


@router.get("/archive/{email_id}/original")
async def download_original(email_id: int, db: AsyncSession = Depends(get_db)):
    return await original_response(db, email_id, trashed=False)


async def original_response(db, email_id, *, trashed: bool):
    path = await original_download_path(db, email_id, trashed=trashed)
    if not path:
        raise HTTPException(status_code=404, detail="Archived original not found")
    return ArchiveOriginalResponse(settings.mail_storage_path, path, email_id, _archive_reader_limit)


@router.get("/archive/{email_id}/attachments/{part_id}")
async def download_attachment(
    email_id: int, part_id: int, original_sha256: str = "", db: AsyncSession = Depends(get_db),
):
    return await attachment_response(db, email_id, part_id, original_sha256, trashed=False)


async def original_download_path(db, email_id, *, trashed: bool):
    visibility = Email.archive_trashed_at.is_not(None) if trashed else Email.archive_trashed_at.is_(None)
    return await db.scalar(select(Email.raw_archive_path).where(Email.id == email_id, visibility))


async def attachment_response(db, email_id, part_id, original_sha256, *, trashed: bool):
    if not 0 < email_id <= 2_147_483_647 or part_id < 0 or not is_original_sha256(original_sha256):
        raise HTTPException(status_code=404, detail=_ATTACHMENT_NOT_FOUND)
    path = await original_download_path(db, email_id, trashed=trashed)
    if not path:
        raise HTTPException(status_code=404, detail=_ATTACHMENT_NOT_FOUND)
    return _ArchiveAttachmentResponse(settings.mail_storage_path, path, part_id, original_sha256)


class _ArchiveAttachmentResponse(Response):
    def __init__(self, root: str, path: str, part_id: int, original_sha256: str):
        super().__init__()
        self.root = root
        self.path = path
        self.part_id = part_id
        self.original_sha256 = original_sha256

    async def __call__(self, scope, receive, send) -> None:
        # Hold a slot from before reading until after the last ASGI send.
        # Slow clients must not accumulate an unbounded number of payloads.
        async with _archive_reader_limit:
            try:
                filename, payload = await to_thread.run_sync(
                    read_attachment, self.root, self.path, self.part_id, self.original_sha256,
                )
            except ArchiveUnavailable:
                response = JSONResponse({"detail": _ATTACHMENT_NOT_FOUND}, status_code=404)
            except ArchiveLimitExceeded:
                response = JSONResponse({"detail": _ATTACHMENT_TOO_LARGE}, status_code=413)
            else:
                async def chunks():
                    for offset in range(0, len(payload), 64 * 1024):
                        yield payload[offset:offset + 64 * 1024]

                response = StreamingResponse(chunks(), media_type="application/octet-stream", headers={
                    "Content-Length": str(len(payload)),
                    "Content-Disposition": attachment_disposition(filename),
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                })
            await response(scope, receive, send)


@router.get("/threads", response_model=ConversationPage)
async def list_conversations(
    archived: bool = False,
    unread: bool = False,
    q: str = Query(default="", max_length=200),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    favorites_only: bool = False,
    important_only: bool = False,
    request: Request = None,
):
    """Find matching threads without excluding their other messages from the counts."""
    # Unthreaded mail still gets a row of its own, without creating a fake thread.
    orphan_id = case((Email.thread_id.is_(None), Email.id))
    group = (Email.thread_id, orphan_id)
    query = q.strip()
    ranked = (
        select(
            Email.id, Email.thread_id, Email.subject, Email.sender, Email.received_at,
            func.substr(Email.body_text, 1, 200).label("preview"),
            func.row_number().over(partition_by=group, order_by=(Email.received_at.desc(), Email.id.desc())).label("rank"),
            func.count().over(partition_by=group).label("message_count"),
            func.sum(case((Email.is_favorite.is_(True), 1), else_=0)).over(partition_by=group).label("favorite_count"),
            func.sum(case((Email.is_important.is_(True), 1), else_=0)).over(partition_by=group).label("important_count"),
            func.max(case((archived_read_state().is_(False), 1), else_=0)).over(partition_by=group).label("unread"),
        )
        .where(Email.is_archived == archived, Email.archive_trashed_at.is_(None))
    )
    if query:
        fields = (Email.subject, Email.sender, Email.body_text)
        # SQLite's built-in case conversion does not handle Cyrillic.
        if db.get_bind().dialect.name == "sqlite":
            matches = or_(*(func.unicode_casefold(field).contains(query.casefold(), autoescape=True) for field in fields))
        else:
            matches = or_(*(field.icontains(query, autoescape=True) for field in fields))
        ranked = ranked.add_columns(func.max(case((matches, 1), else_=0)).over(partition_by=group).label("matches"))
    ranked = ranked.subquery()
    stmt = (
        select(ranked)
        .where(ranked.c.rank == 1)
        .order_by(ranked.c.received_at.desc(), ranked.c.id.desc())
        .offset(offset)
        .limit(limit + 1)
    )
    if unread:
        stmt = stmt.where(ranked.c.unread == 1)
    if favorites_only:
        stmt = stmt.where(ranked.c.favorite_count > 0)
    if important_only:
        stmt = stmt.where(ranked.c.important_count > 0)
    if query:
        stmt = stmt.where(ranked.c.matches == 1)

    rows = (await db.execute(stmt)).mappings().all()
    marks = await load_marks(db, owner=request is not None and getattr(request.state, "panel_cookie_authenticated", False))
    groups = {}
    thread_ids = {row["thread_id"] for row in rows[:limit] if row["thread_id"] is not None}
    if thread_ids:
        for member in await db.execute(select(Email.thread_id, Email.id, Email.sender, Email.received_at).where(
                Email.thread_id.in_(thread_ids), Email.is_archived == archived, Email.archive_trashed_at.is_(None))):
            groups.setdefault(member.thread_id, []).append(member)
    page = [(row, groups.get(row["thread_id"], [row])) for row in rows[:limit]]
    files = await attachment_ids(db, (member.id for _, members in page for member in members))
    return ConversationPage(
        threads=[
            ConversationSummary(
                **marks.summary(m.id for m in members),
                attachment_messages=attachment_messages(members, files),
                key=f"thread-{row['thread_id']}" if row["thread_id"] is not None else f"email-{row['id']}",
                subject=row["subject"] or "(Без темы)",
                sender=row["sender"],
                preview=row["preview"] or "",
                received_at=row["received_at"],
                message_count=row["message_count"],
                unread=bool(row["unread"]),
            )
            for row, members in page
        ],
        has_more=len(rows) > limit,
    )


@router.get("/threads/{key}", response_model=list[ConversationMessage])
async def get_conversation(key: str, archived: bool = False, db: AsyncSession = Depends(get_db)):
    """Return workspace details without embedding the original email HTML."""
    match = re.fullmatch(r"(thread|email)-([1-9][0-9]{0,9})", key)
    if not match or int(match[2]) > 2_147_483_647:
        raise HTTPException(status_code=404, detail="Conversation not found")

    identifier = int(match[2])
    condition = Email.thread_id == identifier if match[1] == "thread" else (
        (Email.id == identifier) & Email.thread_id.is_(None)
    )
    stmt = (
        select(Email)
        .where(condition, Email.is_archived == archived, Email.archive_trashed_at.is_(None))
        .order_by(Email.received_at.desc(), Email.id.desc())
    )
    emails = (await db.scalars(stmt)).all()
    if not emails:
        raise HTTPException(status_code=404, detail="Conversation not found")

    locations, mailbox_locations = await message_read_locations(db, [email.id for email in emails])
    reader_headers = await _reader_headers(db, emails)
    subject = thread_subject(map(stored_title_header, emails))
    messages = []
    budget = ImageBudget()
    for email in emails:
        attachments, downloads, formatted = await _present_email(email, budget=budget)
        location = locations[email.id]
        messages.append(ConversationMessage(
            id=email.id, has_archive_source=email.raw_archive_path is not None,
            folder=location.folder,
            archive_folder_detached=location.folder is not None and location.uid is None,
            read_sync_pending=location.read_sync_pending,
            follow_up=email.follow_up, is_favorite=email.is_favorite, is_important=email.is_important,
            follow_up_version=task_version(email),
            sender=email.sender,
            thread_subject=subject,
            received_at=email.received_at,
            body_text=email.body_text or "",
            formatted=formatted,
            unread=not location.is_read,
            mailbox_locations=mailbox_locations.get(email.id, []),
            attachments=attachments,
            attachment_downloads=downloads,
            **_reader_fields(email, reader_headers.get(email.id, UNKNOWN_HEADERS)),
        ))
    return messages
