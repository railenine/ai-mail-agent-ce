"""Bounded read-only SEARCH/PEEK paging over server-listed mailboxes."""
import hashlib
import json
import re

from fastapi import HTTPException
from sqlalchemy import select

from src.db import Email, EmailMailbox
from src.db.archive_models import LiveMailMark
from src.mail.attachment_indicators import attachment_ids, live_attachment_uids
from src.mail.imap_client import IMAPFolderUnavailable, IMAPReaderMetadataUnavailable
from src.mail.imap_move import IMAPMoveError, listed_mailbox, search_uids
from src.mail.message_marks import unlinked_mark

UID_WINDOW = 2048
PAGE_WINDOWS = 8


async def search_window(session, text, low, high, unread):
    criteria = ["UID", f"{low}:{high}"]
    if unread:
        criteria.append("UNSEEN")
    charset = None
    if text.isascii():
        term = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    else:
        if not {"LITERAL+", "LITERAL-", "IMAP4REV2"} & session.client.protocol.capabilities:
            raise HTTPException(503, detail={"code": "imap_search_charset_unavailable"})
        charset = "UTF-8"
        term = "{%d+}\r\n%s" % (len(text.encode("utf-8")), text)
    criteria.extend(("TEXT", term))
    width = min(UID_WINDOW, high - low + 1)
    response = await session._bounded_folder_response(
        lambda: session.client.uid_search(*criteria, charset=charset), 0, 1024 + 11 * width, line_limit=8, timeout=6,
    )
    if not session.reader_identity_intact:
        raise HTTPException(409, detail={"code": "search_changed"})
    if response.result != "OK":
        raise IMAPReaderMetadataUnavailable("IMAP SEARCH unavailable")
    matches = search_uids(response.lines, limit=width, error="imap_search_unavailable")
    if any(uid < low or uid > high for uid in matches):
        raise IMAPReaderMetadataUnavailable("Unexpected UID in SEARCH")
    return matches


async def uid_at_sequence(session, seq):
    """Translate a page boundary before SEARCH. EXPUNGE can only lower existing ranks."""
    response = await session._bounded_folder_response(
        lambda: session.client.fetch(str(seq), "(UID)"), 0, 2048, line_limit=8, timeout=6,
    )
    if not session.reader_identity_intact or response.result != "OK" or len(response.lines) != 2:
        raise HTTPException(409, detail={"code": "search_changed"})
    match = re.fullmatch(rb"([1-9][0-9]{0,9}) FETCH \(UID ([1-9][0-9]{0,9})\)", response.lines[0], re.I)
    if not match or int(match[1]) != seq or int(match[2]) >= 2**32:
        raise HTTPException(409, detail={"code": "search_changed"})
    return int(match[2])


async def archive_marks(db, path, epoch, low, high, *, favorites_only=False, important_only=False, uids=None):
    box = EmailMailbox
    stmt = select(box.uid, Email.id, Email.is_favorite, Email.is_important, Email.archive_trashed_at).join(
        Email, Email.id == box.email_id
    ).where(box.folder == path, box.uid_validity == epoch, box.uid.between(low, high))
    if favorites_only:
        stmt = stmt.where(Email.is_favorite.is_(True))
    if important_only:
        stmt = stmt.where(Email.is_important.is_(True))
    if uids is not None:
        stmt = stmt.where(box.uid.in_(uids))
    aliases, stars, important = {}, set(), set()
    for row in await db.execute(stmt):
        if row.archive_trashed_at is None:
            aliases[row.uid] = row.id
        if row.is_favorite:
            stars.add(row.uid)
        if row.is_important:
            important.add(row.uid)
    pending = select(LiveMailMark.uid, LiveMailMark.is_favorite, LiveMailMark.is_important).where(
        unlinked_mark(), LiveMailMark.folder == path, LiveMailMark.epoch == epoch,
        LiveMailMark.uid.between(low, high),
    )
    if uids is not None:
        pending = pending.where(LiveMailMark.uid.in_(uids))
    for row in await db.execute(pending):
        if row.is_favorite:
            stars.add(row.uid)
        if row.is_important:
            important.add(row.uid)
    return aliases, stars, important


async def live_page(db, session, req, position):
    _, listed = await session.list_reader_folders(discover_move=False)
    paths = sorted({f.path for f in listed if f.selectable}, key=lambda p: (p != "INBOX", p))
    if req.path:
        if req.path not in paths:
            raise HTTPException(409 if position else 404, detail={"code": "folder_unavailable"})
        paths = [req.path]
    scoped_paths = set(paths)
    identities = sorted((f.path, f.wire_name.hex()) for f in listed if f.path in scoped_paths)
    listing_key = hashlib.sha256(json.dumps(identities).encode()).hexdigest()
    index, expected, before, last_seq, partial = 0, None, None, None, False
    if position:
        old_key, index, expected, before, last_seq, partial = position
        if old_key != listing_key:
            raise HTTPException(409, detail={"code": "search_changed"})

    def continuation():
        return [listing_key, index, expected, before, last_seq, partial] if index < len(paths) else None

    results = []
    budget = PAGE_WINDOWS
    while index < len(paths) and budget > 0 and len(results) < req.limit:
        path = paths[index]
        try:
            folder = listed_mailbox(listed, path)
            epoch, count = await session.examine_reader_folder(folder)
            uidnext = session.last_examine_uidnext
            if count and (type(uidnext) is not int or not 1 < uidnext <= 2**32):
                raise IMAPReaderMetadataUnavailable("UIDNEXT unavailable")
        except (IMAPFolderUnavailable, IMAPReaderMetadataUnavailable, IMAPMoveError):
            if req.path or expected is not None or len(paths) == 1:
                raise
            partial = True
            index += 1
            budget -= 1
            continue
        if expected is not None and (expected != epoch or count and before > uidnext):
            raise HTTPException(409, detail={"code": "search_changed"})
        expected = epoch
        before = (before or uidnext) if count else 1
        last_seq = min(last_seq, count) if last_seq is not None else count
        if not last_seq:
            budget -= 1
        while last_seq and before > 1 and budget > 0 and len(results) < req.limit:
            budget -= 1
            first_seq = max(1, last_seq - UID_WINDOW + 1)
            high = before - 1
            low = 1 if first_seq == 1 else await uid_at_sequence(session, first_seq)
            if low > high:
                # Deletions can move already examined UIDs into this range of sequence numbers.
                last_seq = first_seq - 1
                continue
            favorites = req.filter == "favorite" or req.collection == "favorites"
            priority = req.filter == "important" or req.collection == "important"
            selected = None
            if favorites or priority:
                aliases, stars, important = await archive_marks(
                    db, path, epoch, low, high, favorites_only=favorites, important_only=priority)
                selected = (stars & important) if favorites and priority else (stars if favorites else important)
            matches = set()
            if selected is None or selected:
                matches = await search_window(session, req.q, low, high, req.filter == "unread")
                if selected is not None:
                    matches.intersection_update(selected)
            candidates = sorted(matches, reverse=True)[:req.limit - len(results)]
            if candidates:
                if selected is None:
                    aliases, stars, important = await archive_marks(db, path, epoch, low, high, uids=candidates)
                headers = {h["uid"]: h for h in await session.browse_reader_headers(set(candidates))}
                # Only request structure for current-page UIDs without an
                # indexed original in this same mailbox and UID epoch.
                known = {aliases[uid] for uid in headers if uid in aliases}
                archived_files = await attachment_ids(db, known)
                missing = headers.keys() - aliases.keys()
                live_files = await live_attachment_uids(session, missing) if missing else set()
                if not session.reader_identity_intact:
                    raise HTTPException(409, detail={"code": "search_changed"})
                partial |= len(headers) != len(candidates)
                for uid in candidates:
                    if uid not in headers:
                        continue
                    h = headers[uid]
                    if req.filter == "unread" and not h["unread"]:
                        continue
                    results.append(dict(subject=h["subject"], sender=h["sender"], received_at=h["received_at"],
                                        has_attachments=uid in live_files or aliases.get(uid) in archived_files,
                                        to=h.get("to"), cc=h.get("cc"), unread=h["unread"], is_favorite=uid in stars,
                                        is_important=uid in important,
                                        folder=path, uid_validity=epoch, uid=uid, archive_id=aliases.get(uid),
                                        legacy_key=None, legacy_archived=False, preview=""))
            if len(candidates) < len(matches):
                before = candidates[-1]
            else:
                before = low
                last_seq = first_seq - 1
        if not last_seq or before <= 1:
            index += 1
            expected = before = last_seq = None
    return results, continuation(), partial
