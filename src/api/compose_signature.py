from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import Input, require_owner_session
from src.api.workspace import MoveRoute
from src.db import get_db
from src.db.compose_signature import ComposeSignature
from src.mail.message_marks import owner_key

router = APIRouter(prefix="/signature", dependencies=[Depends(require_owner_session)], route_class=MoveRoute)


class Signature(Input):
    text: str = Field(max_length=4000)
    enabled: bool
    version: int = Field(ge=0, le=2_147_483_646)


@router.get("")
async def get_signature(db: AsyncSession = Depends(get_db)):
    row = await db.get(ComposeSignature, owner_key())
    if row:
        return Signature(text=row.text, enabled=row.enabled, version=row.version)
    return Signature(text="", enabled=False, version=0)


@router.put("")
async def set_signature(value: Signature, db: AsyncSession = Depends(get_db)):
    text = value.text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if any(ord(ch) < 32 and ch not in "\t\n" for ch in text):
        raise HTTPException(422, "В подписи есть недопустимый символ.")
    if value.enabled and not text:
        raise HTTPException(422, "Введите текст подписи.")
    owner = owner_key()
    conflict = HTTPException(409, "Подпись изменилась в другом окне. Скопируйте свои правки и откройте настройки заново.")
    fields = dict(text=text, enabled=value.enabled, version=value.version + 1)
    if value.version == 0:
        db.add(ComposeSignature(owner=owner, **fields))
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise conflict from None
    else:
        match = await db.execute(update(ComposeSignature).where(
            ComposeSignature.owner == owner, ComposeSignature.version == value.version).values(**fields))
        if not match.rowcount:
            raise conflict
    await db.commit()
    return Signature(**fields)
