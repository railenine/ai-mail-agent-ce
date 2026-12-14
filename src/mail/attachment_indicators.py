"""Attachment summaries for the workspace. Never fetch MIME payloads to draw a row."""

from sqlalchemy import select

from src.db import Email
from src.mail.message_marks import batches


def has_attachments(metadata):
    for item in metadata or ():
        if not isinstance(item, dict):
            continue
        if "is_attachment" in item:
            if item["is_attachment"] is True:
                return True
            continue
        # Older archives recorded inline CID resources as non-downloadable
        # slots. Before that, the monitor indexed only named attachments.
        if not item.get("filename"):
            continue
        if item.get("disposition") == "attachment":
            return True
        if item.get("content_id") or item.get("disposition") == "inline":
            continue
        if "download_part_id" in item and item["download_part_id"] is None:
            if str(item.get("content_type", "")).lower().startswith("image/"):
                continue
        return True
    return False


async def attachment_ids(db, ids):
    found = set()
    for batch in batches(set(ids)):
        rows = await db.execute(select(Email.id, Email.attachments_metadata).where(Email.id.in_(batch)))
        found.update(email_id for email_id, metadata in rows if has_attachments(metadata))
    return found


def attachment_messages(members, found):
    return [dict(archive_id=row.id, sender=row.sender, received_at=row.received_at,
                 folder=getattr(row, "folder", None), uid=getattr(row, "uid", None))
            for row in members if row.id in found]


def live_members(index, path, ids):
    """Prefer the selected folder, skipping archived copies with no live UID."""
    for key in ids:
        row = max((m for m in index.locations[key] if m.uid is not None),
                  key=lambda m: m.folder == path, default=None)
        if row is not None:
            yield row


async def live_attachment_uids(client, uids):
    fetch = getattr(client, "browse_attachment_uids", None)
    if not uids or fetch is None:
        return set()
    return await fetch(set(uids))
