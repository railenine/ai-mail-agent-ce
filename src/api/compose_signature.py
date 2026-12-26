import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, field_validator
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import Input, require_owner_session
from src.api.workspace import MoveRoute
from src.db import ComposeLibrary, ComposeSignature, get_db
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
    fields = dict(text=text, enabled=value.enabled, version=value.version + 1)
    await _save_version(db, ComposeSignature, fields,
                        "Подпись изменилась в другом окне. Скопируйте свои правки и откройте настройки заново.")
    return Signature(**fields)


async def _save_version(db, model, fields, message):
    """Claim the previous version in the write itself, even on first save."""
    owner = owner_key()
    previous = fields["version"] - 1
    if previous == 0:
        db.add(model(owner=owner, **fields))
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, message) from None
    else:
        match = await db.execute(update(model).where(
            model.owner == owner, model.version == previous).values(**fields))
        if not match.rowcount:
            raise HTTPException(409, message)
    await db.commit()


class LibraryEntry(Input):
    name: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("name", "text")
    @classmethod
    def clean(cls, value, info):
        value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        allowed = "\n\t" if info.field_name == "text" else ""
        if not value or any(ord(char) < 32 and char not in allowed for char in value):
            raise HTTPException(422, "Проверьте название и текст. Пустые поля и управляющие символы недопустимы.")
        return value


class Template(LibraryEntry):
    text: str = Field(min_length=1, max_length=20_000)

    @field_validator("text")
    @classmethod
    def placeholders(cls, text):
        # Plain text substitutions only. No HTML, evaluation or mailbox lookups.
        remaining = re.sub(r"(?<!\{)\{\{([^{}\r\n]{1,100})\}\}(?!\})",
                           lambda match: "" if match[1].strip() else match[0], text)
        if "{{" in remaining or "}}" in remaining:
            raise HTTPException(422, "Проверьте переменные шаблона. Пример заполнения — {{Номер заказа}}.")
        return text


class Library(Input):
    templates: list[Template]
    signatures: list[LibraryEntry]
    version: int = Field(ge=0, le=2_147_483_646)

    @field_validator("templates", "signatures")
    @classmethod
    def unique_names(cls, entries):
        if len({item.name.casefold() for item in entries}) != len(entries):
            raise HTTPException(422, "Такое название уже используется. Выберите другое.")
        return entries


@router.get("/library")
async def get_library(db: AsyncSession = Depends(get_db)):
    row = await db.get(ComposeLibrary, owner_key())
    if row:
        return Library(templates=row.templates, signatures=row.signatures, version=row.version)
    # Seed without writing on GET. An explicitly emptied library stays empty.
    return Library(version=0, signatures=[], templates=[
        Template(name="Подтверждение поставки",
                 text="Подтверждаю поставку {{Номер поставки}}. Дата приёмки — {{Дата приёмки}}."),
        Template(name="Запрос документов",
                 text="Прошу прислать документ «{{Документ}}» по заказу {{Номер заказа}}."),
    ])


@router.put("/library")
async def set_library(value: Library, db: AsyncSession = Depends(get_db)):
    # The existing default signature is independent of this collection.
    # Editing or deleting a saved variant cannot change future drafts implicitly.
    fields = value.model_dump()
    fields["version"] += 1
    await _save_version(db, ComposeLibrary, fields, "Шаблоны или подписи изменились в другом окне. Откройте список заново.")
    return fields
