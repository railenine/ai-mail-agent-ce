"""Owner-only file changes share the draft's optimistic version with edits and sending."""

import re
import unicodedata
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import unquote
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import conflict, owned, require_owner_session
from src.api.workspace import MoveRoute
from src.db import ComposeDraft, get_db
from src.db.draft_attachments import ComposeDraftFile
from src.mail import draft_attachments as files
from src.mail.compose_service import ComposeError
from src.mail.message_marks import owner_key


router = APIRouter(prefix="/compose", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
Version = Annotated[int, Query(gt=0, le=2_147_483_647)]


def _filename(header: str) -> str:
    invalid = HTTPException(422, detail="Проверьте имя файла.")
    if not header.isascii() or len(header) > 3072 or re.search(r"%(?![0-9a-fA-F]{2})", header):
        raise invalid
    try:
        name = unquote(header, errors="strict").strip()
    except UnicodeDecodeError:
        raise invalid from None
    if (not name or len(name) > 255 or name in {".", ".."} or "/" in name or "\\" in name
            or any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in name)
            or any(unicodedata.bidirectional(char) in {"RLO", "LRO", "RLE", "LRE", "PDF", "RLI", "LRI", "FSI", "PDI"}
                   for char in name)):
        raise invalid
    return name


def _state(row):
    return {"version": row.version, "uploaded_files": [file.summary() for file in row.uploads]}


async def _editable(db, draft_id, version):
    row = await owned(db, draft_id)
    if row.version != version or row.status != "draft":
        raise conflict()
    return row


async def _claim(db, draft_id, version):
    matched = await db.scalar(update(ComposeDraft).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.id == draft_id,
        ComposeDraft.version == version, ComposeDraft.status == "draft",
    ).values(version=version + 1, updated_at=datetime.now(UTC), error=None)
      .returning(ComposeDraft.id).execution_options(synchronize_session=False))
    if not matched:
        await db.rollback()
        raise conflict()


async def _store_and_present(db, draft_id):
    await db.flush()
    result = _state(await owned(db, draft_id))
    await db.commit()
    return result


@router.get("/{draft_id}/files")
async def list_files(draft_id: str, db: AsyncSession = Depends(get_db)):
    return _state(await owned(db, draft_id))


@router.post("/{draft_id}/files")
async def upload_file(draft_id: str, version: Version, request: Request,
                      x_file_name: Annotated[str, Header()], db: AsyncSession = Depends(get_db)):
    row = await _editable(db, draft_id, version)
    name = _filename(x_file_name)
    if request.headers.get("content-type", "").lower() != "application/octet-stream":
        raise HTTPException(415, detail="Передайте содержимое выбранного файла.")
    if len(row.uploads) >= files.MAX_FILES:
        raise HTTPException(413, detail="В одном письме можно прикрепить до 30 файлов.")
    selected = set(row.attachment_ids)
    forwarded_bytes = sum(item["size"] for item in row.attachments if item["id"] in selected)
    uploaded_bytes = sum(file.size for file in row.uploads)
    await db.commit()  # A slow client must not hold a database connection while uploading.

    def check_size(size):
        if size > files.MAX_FILE_BYTES:
            raise HTTPException(413, detail="Размер одного файла превышает 10 МиБ.")
        try:
            files.check_total_size(uploaded_bytes + size, forwarded_bytes)
        except ComposeError as exc:
            raise HTTPException(exc.status_code, detail=exc.detail) from exc

    declared = request.headers.get("content-length")
    if declared is not None:
        if not re.fullmatch(r"[0-9]{1,19}", declared):
            raise HTTPException(400, detail="Некорректная длина файла.")
        check_size(int(declared))
    content = bytearray()
    async for chunk in request.stream():
        check_size(len(content) + len(chunk))
        content.extend(chunk)
    if declared is not None and int(declared) != len(content):
        raise HTTPException(400, detail="Размер загруженного файла отличается от заявленного.")
    await _claim(db, draft_id, version)
    db.add(ComposeDraftFile(id=str(uuid4()), draft_id=draft_id, position=version,
                            name=name, size=len(content), payload=bytes(content)))
    return await _store_and_present(db, draft_id)


@router.delete("/{draft_id}/files/{file_id}")
async def remove_file(draft_id: str, file_id: str, version: Version, db: AsyncSession = Depends(get_db)):
    row = await _editable(db, draft_id, version)
    if not any(file.id == file_id for file in row.uploads):
        raise HTTPException(404, detail="Вложение не найдено в этом черновике.")
    await _claim(db, draft_id, version)
    await db.execute(delete(ComposeDraftFile).where(
        ComposeDraftFile.id == file_id, ComposeDraftFile.draft_id == draft_id,
    ))
    return await _store_and_present(db, draft_id)
