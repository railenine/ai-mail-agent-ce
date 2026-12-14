"""Select the reader's title without expanding the conversation."""

import asyncio
import re
from collections.abc import Iterable
from datetime import UTC, datetime

from aioimaplib import AioImapException

from src.mail.folder_browse import FolderHeader, cargo_scope, nov_scope


_ROOT_FOLDER_LIMIT = 8
_ROOT_ID_LIMIT = 4
_ROOT_LOOKUP_SECONDS = 1.0
_MESSAGE_ID = re.compile(r"<[^\s<>\x00-\x1f\x7f]{1,240}>", re.ASCII)


def _parents(header):
    return tuple(identifier for identifier in header.identifiers if identifier != header.message_id)


def _opening_key(header):
    date = header.received_at
    if date is not None and date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return date is None, date, header.uid, header.message_id or "", header.subject


def _root_ids(headers):
    first_refs, later_refs = {}, set()
    for header in headers:
        parents = _parents(header)
        if parents:
            first_refs.setdefault(parents[0], None)
            later_refs.update(parents[1:])
    # A later reference is an intermediate reply even if that message itself
    # has lost its threading headers.
    return [ref for ref in first_refs if ref not in later_refs]


def _roots(headers):
    proven = set(_root_ids(headers))
    return [header for header in headers if header.message_id in proven and not _parents(header)]


def thread_subject(headers: Iterable[FolderHeader]) -> str:
    """Prefer a verified opening ancestor; otherwise use the earliest known member."""
    headers = list(headers)
    first = min(_roots(headers) or headers, key=_opening_key, default=None)
    return (first.subject.strip() if first is not None else "") or "(Без темы)"


def stored_title_header(row) -> FolderHeader:
    return FolderHeader(row.id, row.subject or "", row.sender, row.received_at, False,
                        row.message_id, tuple(row.imap_identifiers or ()))


def live_title_header(message: dict) -> FolderHeader:
    return FolderHeader(message["uid"], message.get("subject") or "", message.get("sender", ""),
                        message.get("received_at"), False, message.get("message_id"),
                        tuple(message.get("identifiers", ())))


async def live_reader_subject(client, folder, folders, messages, *, examine_folder=None) -> str:
    """Best-effort header lookup for a known root omitted by the detail cap."""
    headers = list(map(live_title_header, messages))
    fallback = thread_subject(headers)
    if not headers or _roots(headers):
        return fallback

    loaded = {header.message_id for header in headers}
    wanted = [ref for ref in _root_ids(headers) if ref not in loaded and ref.isascii()
              and _MESSAGE_ID.fullmatch(ref)][:_ROOT_ID_LIMIT]
    # Reuse the IMAP client's bounded header-only SEARCH/FETCH primitive.
    # Its SEARCH is substring-based, so verify each returned own ID below.
    candidate_headers = getattr(client, "_candidate_headers", None)
    if not wanted or candidate_headers is None:
        return fallback
    examine_folder = examine_folder or client.examine_folder

    remaining = set(wanted)
    found = []
    scopes = {cargo_scope(header.subject) for header in headers} if folder.by_cargo else None
    novs = {nov_scope(header.subject) for header in headers} - {""} if folder.by_cargo else set()

    def in_scope(header):
        if scopes is None:
            return True
        cargo = cargo_scope(header.subject)
        return cargo in scopes and bool(cargo or not novs or nov_scope(header.subject) in novs)

    candidates = [folder, *sorted(
        (item for item in folders if item.selectable and item.path != folder.path),
        key=lambda item: ({"sent": 0, "inbox": 1, "trash": 3, "drafts": 3}.get(item.kind, 2),
                          item.path.casefold(), item.path),
    )]
    try:
        async with asyncio.timeout(_ROOT_LOOKUP_SECONDS):
            for candidate in candidates[:_ROOT_FOLDER_LIMIT]:
                try:
                    _, count = await examine_folder(candidate)
                    if not count:
                        continue
                    criteria = [
                        'HEADER Message-ID "{}"'.format(ref.replace("\\", "\\\\").replace('"', '\\"'))
                        for ref in wanted if ref in remaining
                    ]
                    matches, _ = await candidate_headers(criteria, False)
                except (OSError, AioImapException, ValueError, TimeoutError):
                    continue
                for header in matches:
                    if header.message_id in remaining and not _parents(header) and in_scope(header):
                        found.append(header)
                remaining.difference_update(header.message_id for header in found)
                if not remaining:
                    break
    except TimeoutError:
        pass
    return thread_subject(found) if found else fallback
