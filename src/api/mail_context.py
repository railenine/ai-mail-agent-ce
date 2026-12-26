"""Explicit thread overview visits and owner-confirmed glossary for Hermes."""
import asyncio
import sqlite3
import unicodedata
from datetime import timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AfterValidator, Field, StringConstraints, model_validator
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import archive_assist
from src.api.archive_assist import ArchiveId
from src.api.compose import Input, require_owner_session
from src.api.mail_settings import Revision, private
from src.api.workspace import MoveFolderPath, MoveRoute
from src.db import Email, get_db
from src.mail import context_store
from src.mail.conditional_threads import setting_key
from src.mail.archive_threads import _html_text
from src.mail.message_marks import batches
from src.mail.owner_work_profile import single_line

router = APIRouter(prefix="/context", route_class=MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])


class Overview(Input):
    email_id: ArchiveId
    thread_anchor: ArchiveId
    folder_path: MoveFolderPath | None = None
    agent_folder_id: ArchiveId | None = None

    @model_validator(mode="after")
    def one_group(self):
        if self.folder_path is not None and self.agent_folder_id is not None:
            raise ValueError("Choose one folder")
        return self


class Term(Input):
    term: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160), AfterValidator(single_line)]
    meaning: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1600)]

    @model_validator(mode="after")
    def clean_definition(self):
        self.meaning = self.meaning.replace("\r\n", "\n")
        single_line(self.meaning.replace("\n", " "))
        return self


class Glossary(Input):
    items: list[Term] = Field(max_length=1024)

    @model_validator(mode="after")
    def unique(self):
        keys = {" ".join(unicodedata.normalize("NFKC", item.term).casefold().split()) for item in self.items}
        if len(keys) != len(self.items):
            raise ValueError("Duplicate glossary term")
        return self


class GlossaryUpdate(Glossary):
    revision: Revision


async def _store(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except context_store.ChangedGlossary:
        raise HTTPException(409, "Словарь изменился в другой вкладке. Обновите список.") from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Данные контекста временно недоступны.") from None


def _glossary(update=None):
    revision, raw = context_store.glossary(
        update.revision if update else None,
        update.model_dump_json(exclude={"revision"}) if update else None,
    )
    return dict(revision=revision, **Glossary.model_validate_json(raw).model_dump())


@router.get("/glossary")
async def get_glossary():
    return await _store(_glossary)


@router.put("/glossary")
async def set_glossary(update: GlossaryUpdate):
    return await _store(_glossary, update)


async def glossary_items() -> list[dict]:
    return (await get_glossary())["items"]


def _excerpt(row):
    body = row.body or ""
    if not body.strip() and row.markup:
        body, _ = _html_text(row.markup)
    date = row.received_at
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return {"id": row.id, "sender": row.sender, "date": date.isoformat(),
            "quote": " ".join(body.split())[:320]}


def plain_excerpt(limit):
    """Treat a whitespace-only text part as missing so HTML fallback still works."""
    excerpt = func.substr(Email.body_text, 1, limit)
    nonblank = excerpt
    for char in ("\r", "\n", "\t", "\u00a0"):
        nonblank = func.replace(nonblank, char, " ")
    return case((func.trim(nonblank) != "", excerpt))


async def _fresh(db, candidates):
    # Load bounded snippets for newly encountered ids only. No IMAP access,
    # attachments, read receipts, model calls, notes or drafts.
    plain = plain_excerpt(1024)
    markup = case((plain.is_(None), func.substr(Email.body_html, 1, 8192)))
    excerpts = {}
    for batch in batches(candidates):
        rows = (await db.execute(select(
            Email.id, Email.sender, Email.received_at, plain.label("body"), markup.label("markup"),
        ).where(Email.id.in_(batch), Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None)))).all()
        excerpts.update(await asyncio.to_thread(lambda: {row.id: _excerpt(row) for row in rows}))
    return excerpts


@router.post("/overview")
async def overview(action: Overview, db: AsyncSession = Depends(get_db)):
    ids, partial = await archive_assist.member_ids(db, action.email_id, action)
    group_key = setting_key(action.folder_path, action.agent_folder_id)
    candidates = await _store(context_store.unseen_ids, group_key, ids)
    excerpts = await _fresh(db, candidates)
    if len(excerpts) != len(candidates):
        raise HTTPException(409, "Переписка изменилась. Откройте обзор ещё раз.")
    previous, visited, fresh = await _store(context_store.record_visit, group_key, ids)
    return {"previous": previous, "visited": visited, "total": len(ids), "partial": partial,
            "fresh": [excerpts[mid] for mid in fresh]}
