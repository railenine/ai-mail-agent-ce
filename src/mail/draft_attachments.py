"""Size limits and MIME assembly for files selected in the compose editor."""

import asyncio
import mimetypes

from sqlalchemy import delete, select

from src.db.draft_attachments import ComposeDraftFile


MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_FILES = 30


def check_total_size(uploaded_bytes: int, forwarded_bytes: int):
    if uploaded_bytes + forwarded_bytes > MAX_TOTAL_BYTES:
        from src.mail.compose_service import ComposeError

        raise ComposeError(413, "Суммарный размер вложений письма превышает 20 МиБ.")


async def add_to_message(db, draft_id, mime, *, forwarded_bytes: int):
    # A legacy forward can use the full original-message limit. Apply the
    # combined budget only when at least one uploaded file is actually present.
    if draft_id is None:
        return
    files = await db.stream(select(ComposeDraftFile.name, ComposeDraftFile.payload).where(
        ComposeDraftFile.draft_id == draft_id,
    ).order_by(ComposeDraftFile.position).execution_options(yield_per=1))
    uploaded_bytes = 0
    try:
        async for name, payload in files:
            uploaded_bytes += len(payload)
            check_total_size(uploaded_bytes, forwarded_bytes)
            kind, encoding = mimetypes.guess_type(name)
            if not kind or encoding or kind.startswith(("multipart/", "message/")):
                kind = "application/octet-stream"
            major, minor = kind.split("/", 1)
            await asyncio.to_thread(mime.add_attachment, payload, maintype=major, subtype=minor, filename=name,
                                    cte="base64")
    finally:
        await files.close()


async def clear_uploaded_files(db, draft_id):
    await db.execute(delete(ComposeDraftFile).where(ComposeDraftFile.draft_id == draft_id))
