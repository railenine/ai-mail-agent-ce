"""Persist only completed conversations, never the transient model input."""
from datetime import UTC
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, select

from src.api.archive_assist import ArchiveId, Assistance, member_ids
from src.db import ChatExchange
from src.mail.message_marks import batches

PAGE_SIZE = 24
SAVED_PRESETS = (None, "summary", "translate", "draft")


class Conversation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Literal["thread", "mailbox"]
    email_id: ArchiveId | None = None
    thread_anchor: ArchiveId | None = None
    folder_path: str | None = Field(default=None, min_length=1, max_length=1024)
    agent_folder_id: ArchiveId | None = None

    @model_validator(mode="after")
    def check_target(self):
        if self.scope == "mailbox":
            if any(x is not None for x in (self.email_id, self.thread_anchor, self.folder_path, self.agent_folder_id)):
                raise ValueError("Mailbox history has no thread")
        else:
            if self.email_id is None:
                raise ValueError("Choose a letter")
            self.action()  # Apply the same folder and anchor constraints as a chat request.
        return self

    def action(self):
        return Assistance(action="summary", thread_anchor=self.thread_anchor,
                          folder_path=self.folder_path, agent_folder_id=self.agent_folder_id)

    async def members(self, db):
        if self.scope == "mailbox":
            return None
        # A new reply, a move or a search hit can change the displayed anchor.
        # Resolve membership from the archive, never from a client-supplied list.
        ids, _ = await member_ids(db, self.email_id, self.action())
        return set(ids)


class HistoryPage(Conversation):
    before: ArchiveId | None = None


def exchange(job, payload, result):
    # Do not copy previous turns, selected excerpts, drafts of notes, model
    # prompts, or private metadata returned by future tools into the log.
    context = payload.model_dump(include={
        "scope", "email_id", "thread_anchor", "folder_path", "agent_folder_id", "preset", "instruction",
    })
    answer = {key: result[key] for key in ("text", "partial", "kind")}
    answer["sources"] = [{"id": s["id"], "subject": s.get("subject")} for s in result["sources"]]
    return ChatExchange(job_id=str(job.id), owner=job.history_owner, email_id=payload.email_id,
                        context=context, result=answer)


def predicates(owner, members):
    for group in ([None] if members is None else batches(members)):
        yield (ChatExchange.owner == owner,
               ChatExchange.email_id.is_(None) if group is None else ChatExchange.email_id.in_(group))


async def page(db, owner, request):
    members = await request.members(db)
    ids = []
    for conditions in predicates(owner, members):
        query = select(ChatExchange.id).where(*conditions)
        if request.before is not None:
            query = query.where(ChatExchange.id < request.before)
        ids.extend(await db.scalars(query.order_by(ChatExchange.id.desc()).limit(PAGE_SIZE + 1)))
    ids.sort(reverse=True)
    rows = await db.scalars(select(ChatExchange).where(
        ChatExchange.owner == owner, ChatExchange.id.in_(ids[:PAGE_SIZE])
    ).order_by(ChatExchange.id))
    items = []
    for row in rows:
        # SQLite's CURRENT_TIMESTAMP is UTC but carries no offset.
        stamp = row.created_at
        items.append({"id": row.job_id, "status": "done", "context": row.context, "result": row.result,
                      "created_at": stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC), "saved": True})
    return {"items": items, "before": ids[PAGE_SIZE - 1] if len(ids) > PAGE_SIZE else None}


async def erase(db, owner, members):
    count = 0
    for conditions in predicates(owner, members):
        result = await db.execute(delete(ChatExchange).where(*conditions))
        count += result.rowcount
    await db.commit()
    return count
