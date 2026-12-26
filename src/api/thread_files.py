"""On-demand metadata for files of the reader's verified archive originals."""

from email.errors import MessageError
from hashlib import sha256
import re
from typing import Annotated

from anyio import to_thread
from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import workspace
from src.api.compose import Input, require_owner_session
from src.config import settings
from src.db import Email, get_db
from src.mail.message_marks import owner_key
from src.mail.archive_attachments import (
    ArchiveLimitExceeded, ArchiveUnavailable, attachment_parts, payload_is_downloadable, read_verified_original,
)

router = APIRouter(prefix="/thread-files", route_class=workspace.MoveRoute, dependencies=[Depends(require_owner_session)])
# A named inline image may be a useful illustration. Only default-hide clear
# signature candidates, never a document or an explicitly attached picture.
_SIGNATURE = re.compile(r"(?:logo|signature|подпись|логотип|facebook|instagram|linkedin|twitter)", re.I)


class FileQuery(Input):
    archive_ids: list[Annotated[int, Field(gt=0, le=2_147_483_647)]] = Field(min_length=1, max_length=8)


def source_ref(email_id: int, path: str) -> str:
    """Compare catalog and verified MIME revisions without exposing the storage path."""
    return sha256(f"{owner_key()}:{email_id}:{path}".encode()).hexdigest()


def _inspect_original(path: str) -> dict | None:
    try:
        original = read_verified_original(settings.mail_storage_path, path)
        files = []
        for item in attachment_parts(original.message):
            part = item.part
            payload = part.get_payload(decode=True) if item.downloadable else None
            if not payload_is_downloadable(part, payload):
                payload = None
            inline = (part.get_content_maintype() == "image" and part.get_content_disposition() != "attachment"
                      and (part.get_content_disposition() == "inline" or "Content-ID" in part))
            files.append({
                "part_id": item.part_id,
                "filename": item.filename,
                "size": len(payload) if payload is not None else None,
                "digest": sha256(payload).hexdigest() if payload is not None else None,
                "signature": bool(inline and _SIGNATURE.search(item.filename)),
            })
        return {"original_sha256": original.sha256, "files": files}
    except (ArchiveUnavailable, ArchiveLimitExceeded, MessageError, RecursionError,
            ValueError, LookupError, TypeError, AttributeError):
        return None


@router.post("")
async def thread_files(query: FileQuery, request: Request, db: AsyncSession = Depends(get_db)):
    """No mutation, no IMAP and no payload transfer. Bound work independently of thread size."""
    rows = (await db.execute(select(Email.id, Email.raw_archive_path).where(
        Email.id.in_(query.archive_ids), Email.archive_trashed_at.is_(None)
    ))).all()
    # Release the read transaction before potentially expensive parsing.
    await db.rollback()
    result = {}
    for email_id, path in rows:
        if await request.is_disconnected():
            break
        if path:
            meta = await to_thread.run_sync(_inspect_original, path, limiter=workspace._archive_reader_limit)
            if meta is not None:
                result[email_id] = dict(meta, source_ref=source_ref(email_id, path))
    return {"originals": result}
