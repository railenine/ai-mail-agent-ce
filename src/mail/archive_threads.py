"""Shared archive grouping and bounded HTML extraction for the workspace and Hermes."""

import asyncio
import hashlib
import re
from dataclasses import replace

from sqlalchemy import Text, case, cast, func, select

from src.mail.folder_browse import FolderHeader, _PlainHTML, group_headers


HTML_CHARS = 1_048_576
MAX_INDEX_ROWS = 50_000
MAX_INDEX_BYTES = 32 * 1024 * 1024
MAX_REFS_CHARS = 65_536


class ArchiveIndexLimit(RuntimeError):
    """The archive headers exceed the budget for a complete group calculation."""


async def _headers(db, columns):
    # Bound one JSON value before transferring it. An unusual References chain
    # must either participate in full or make the calculation fail explicitly.
    ref_size = func.length(cast(columns.imap_identifiers, Text))
    refs = case((ref_size <= MAX_REFS_CHARS, columns.imap_identifiers)).label("refs")
    stmt = select(columns.id, columns.subject, columns.sender, columns.received_at, columns.message_id,
                  refs, ref_size.label("ref_size")).order_by(columns.id).limit(MAX_INDEX_ROWS + 1)
    stream = await db.stream(stmt.execution_options(yield_per=256))
    headers, uncertain_refs, unknown = [], set(), set()
    budget = 0
    try:
        async for row in stream:
            ids = row.refs or []
            if ((row.ref_size or 0) > MAX_REFS_CHARS or len(headers) >= MAX_INDEX_ROWS
                    or not isinstance(ids, list) or not all(isinstance(s, str) for s in ids)):
                raise ArchiveIndexLimit()
            budget += 128 + sum(len(s.encode("utf-8")) for s in (row.subject or "", row.sender,
                                                                 row.message_id, *ids))
            if budget > MAX_INDEX_BYTES:
                raise ArchiveIndexLimit()
            own = row.message_id if re.fullmatch(r"<[^<>\s]+>", row.message_id) else None
            if own is None:
                # A digest may represent an absent or reused Message-ID. Without
                # access to the raw MIME file, its parentage cannot be verified.
                unknown.add(row.id)
                uncertain_refs.update(ids)
            identifiers = tuple(dict.fromkeys((*ids, own))) if own else ()
            headers.append(FolderHeader(row.id, row.subject or "(Без темы)", row.sender,
                                        row.received_at, False, own, identifiers))
    finally:
        await stream.close()
    return headers, unknown, uncertain_refs


def archive_groups(headers, unknown, uncertain_refs, cargo):
    """Yield groups once for multiple anchors with the same grouping mode."""
    uncertain = set(unknown)
    no_topic = set(unknown)
    if uncertain_refs:
        verified = []
        for header in headers:
            if uncertain_refs.intersection(header.identifiers):
                uncertain.add(header.uid)
                identifiers = tuple(i for i in header.identifiers if i not in uncertain_refs)
                if header.message_id in uncertain_refs and not identifiers:
                    no_topic.add(header.uid)
                header = replace(header, identifiers=identifiers)
            verified.append(header)
        headers = verified
    groups = group_headers(headers, by_cargo=cargo, no_topic_match=no_topic)
    for members in groups:
        yield members, any(h.uid in uncertain for h in members)


def _group(headers, unknown, uncertain_refs, anchor, cargo):
    for members, partial in archive_groups(headers, unknown, uncertain_refs, cargo):
        if any(h.uid == anchor for h in members):
            members.sort(key=lambda h: (h.received_at, h.uid))
            digest = hashlib.blake2b(digest_size=12)
            digest.update(anchor.to_bytes(4, "big"))
            digest.update(bytes((partial, cargo)))
            for h in members:
                digest.update(h.uid.to_bytes(4, "big"))
            return members, partial, digest.hexdigest()
    raise LookupError("Unknown archive message")


class _ArchivePlainHTML(_PlainHTML):
    def add(self, value):
        # Bound expansion from deeply nested blockquotes in imported mail.
        self.parts.append((min(self.quote_depth, 12), value))


def _html_text(markup):
    parser = _ArchivePlainHTML()
    try:
        parser.feed(markup)
        parser.close()
    except (AssertionError, ValueError):
        return "", "html_unreadable"
    return parser.text(), "html_text"


def cargo_mode(paths):
    # An anchor whose only locations are in the movement subtree uses the same
    # cargo rules as that workspace; a detached or multi-context anchor uses
    # the standard References/subject-sender rules.
    return bool(paths) and all(any(part.strip().casefold() == "перемещения"
                                    for part in re.split(r"[./]", path)) for path in paths)


async def resolve_archive_group(db, anchor_id, paths, columns):
    """Identify an archived conversation from the selected message and its folder paths."""
    cargo = cargo_mode(paths)
    headers, unknown, uncertain_refs = await _headers(db, columns)
    return await asyncio.to_thread(
        _group, headers, unknown, uncertain_refs, anchor_id, cargo)
