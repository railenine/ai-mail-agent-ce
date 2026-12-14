"""Classify old attachment slots once, outside list requests.

Run python -m scripts.index_attachment_indicators for a read-only summary.
Pass --apply to add only the missing is_attachment booleans.
"""
import argparse
import asyncio
from collections import Counter
from email.errors import MessageError

from sqlalchemy import select, update

from src.config import settings
from src.db import AsyncSessionLocal, Email
from src.mail.archive_attachments import (
    ArchiveLimitExceeded, ArchiveUnavailable, attachment_parts, read_verified_original,
)


def classify(root, path, metadata):
    try:
        original = read_verified_original(root, path, preview=True)
        parts = list(attachment_parts(original.message))
        if len(parts) != len(metadata):
            return None
        classified = []
        for item, part in zip(metadata, parts):
            if not isinstance(item, dict) or item.get("filename") != part.filename:
                return None
            if item.get("content_type", part.part.get_content_type()) != part.part.get_content_type():
                return None
            classified.append({"is_attachment": part.is_attachment, **item})
        return classified
    except (ArchiveUnavailable, ArchiveLimitExceeded, MessageError, ValueError, LookupError,
            TypeError, RecursionError, AttributeError):
        return None


async def index_archive(sessions, root, *, apply=False):
    counts = Counter()
    cursor = 0
    columns = (Email.id, Email.raw_archive_path, Email.attachments_metadata)
    while True:
        async with sessions() as db:
            page = (await db.execute(select(*columns).where(
                Email.id > cursor, Email.raw_archive_path.is_not(None),
            ).order_by(Email.id).limit(100))).all()
        if not page:
            return counts
        changes = {}
        for key, path, metadata in page:
            cursor = key
            if not isinstance(metadata, list) or not any(
                isinstance(item, dict) and "is_attachment" not in item for item in metadata
            ):
                continue
            counts["candidates"] += 1
            result = await asyncio.to_thread(classify, root, path, metadata)
            if result is None:
                counts["unverified"] += 1
                continue
            counts["verified"] += 1
            if not any(item["is_attachment"] for item in result):
                counts["inline_only"] += 1
            changes[key] = (path, metadata, result)

        if not apply or not changes:
            continue
        # Recheck the locked rows after the slow filesystem reads. Leave
        # concurrent imports and any changed attachment indexes untouched.
        async with sessions.begin() as db:
            locked = select(*columns).where(Email.id.in_(changes)).order_by(Email.id).with_for_update()
            for key, current_path, current in (await db.execute(locked)).all():
                path, metadata, result = changes[key]
                if current_path == path and current == metadata:
                    await db.execute(update(Email).where(Email.id == key).values(attachments_metadata=result))
                    counts["updated"] += 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(dict(asyncio.run(index_archive(AsyncSessionLocal, settings.mail_storage_path, apply=args.apply))))
