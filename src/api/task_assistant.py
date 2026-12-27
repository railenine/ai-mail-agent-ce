"""Short-lived, task-only Hermes questions and opt-in completion of a single flag."""
from datetime import UTC, datetime
from email.utils import parseaddr
from hashlib import sha256
import json
import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import archive_assist, flag_tasks, mail_chat_jobs
from src.api.compose import Input, require_owner_session
from src.api.context_analysis import SAFETY
from src.api.followup import utc, zone
from src.api.workspace import MoveRoute
from src.config import settings
from src.db import Email, MailPlan, ReplyWait, get_db
from src.mail.archive_guard import archive_folder_lock
from src.mail.archive_purge import purge_lock
from src.mail.message_marks import batches, owner_key

router = APIRouter(prefix="/flag-tasks/assistant", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
SAMPLE = 20
MODES = {
    "summary": "Дай сводку активных задач.",
    "attention": "Объясни, какие задачи требуют внимания и почему.",
    "waiting": "Перечисли ожидания ответа и сроки напоминаний.",
    "new_mail": "Укажи изменения в последних входящих письмах по задачам.",
    "completion": "Предложи завершение только при явном подтверждении выполнения в тексте. "
                  "Не считай полученный ответ сам по себе признаком выполнения.",
    "priorities": "Расположи задачи по приоритету, объясни порядок и предложи следующие действия.",
}
PROMPT = (
    " Отвечай на русском только по переданным активным задачам. Видны лишь короткие выдержки. "
    "Не делай выводов по отсутствию данных, не утверждай, что изменил статус. "
    "Верни только JSON вида {\"text\":\"краткий ответ\",\"sources\":[{\"number\":1,"
    "\"reason\":\"обоснование по этой задаче\",\"complete\":false}]}. Для каждого вывода "
    "сошлись на number из tasks. Не повторяй номер. Не включай ссылки и разметку. "
    "Только в режиме completion разрешено предлагать завершение через complete=true. "
)


class Question(Input):
    preset: Literal["summary", "attention", "waiting", "new_mail", "completion", "priorities"]
    instruction: str = Field(default="", max_length=1600)


class Confirmation(Input):
    job_id: str = Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
    task_id: str = Field(pattern=r"^(?:archive-[1-9][0-9]{0,9}|imap-[a-f0-9]{64})$")
    version: str = Field(pattern=r"^[a-f0-9]{32}$")
    confirm: bool


class Finding(Input):
    number: int = Field(ge=1, le=SAMPLE)
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
    complete: bool = False


class Answer(Input):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3600)]
    sources: list[Finding] = Field(min_length=1, max_length=SAMPLE)


async def _incoming(db, board, active):
    """Newest incoming message in each distinct board conversation, metadata only."""
    members = {}
    for row in active:
        if row["archive_id"] and row["activity_at"] > row["received_at"]:
            key = row["thread_key"]
            members[key] = board["thread_members"].get(key, row["thread_ids"])
    own = {addr.strip().casefold() for addr in (settings.imap_user, settings.smtp_user, settings.smtp_from_address)}
    incoming = {}
    for batch in batches({mid for ids in members.values() for mid in ids}):
        query = select(Email.id, Email.received_at, Email.sender).where(
            Email.id.in_(batch), Email.archive_trashed_at.is_(None))
        for item in await db.execute(query):
            address = parseaddr(item.sender or "")[1].casefold()
            if address and address not in own:
                incoming[item.id] = (utc(item.received_at), item.id)
    return {key: max((incoming[mid] for mid in ids if mid in incoming), default=None)
            for key, ids in members.items()}


async def _context(db, preset, *, only_archive_id=None):
    # Use the board's identities (including promoted IMAP originals), not a
    # second grouping by subject. Do not reconcile waits or open IMAP here.
    board = await flag_tasks._board(db, only_archive_id=only_archive_id)
    active = [row for row in board["items"] if row["follow_up"] in ("todo", "in_progress")]
    owner, now = owner_key(), datetime.now(UTC)
    plans, waits = {}, {}
    for batch in batches(row["key"] for row in active):
        query = select(MailPlan).where(MailPlan.owner == owner, MailPlan.key.in_(batch))
        plans.update((plan.key, plan) for plan in await db.scalars(query))
    for batch in batches(row["archive_id"] for row in active if row["archive_id"]):
        query = select(ReplyWait).where(ReplyWait.owner == owner, ReplyWait.email_id.in_(batch),
                                        ReplyWait.ended_at.is_(None)).order_by(ReplyWait.remind_on)
        for wait in await db.scalars(query):
            waits.setdefault(wait.email_id, wait)

    incoming = await _incoming(db, board, active) if preset in ("new_mail", "completion") else {}
    matched = []
    for task in active:
        plan = plans.get(task["key"])
        wait = waits.get(task["archive_id"])
        due = plan.due_date if plan else None
        due_now = bool(due and due <= now.astimezone(zone(plan.timezone or "UTC")).date())
        remind = bool(wait and wait.remind_on <= now.astimezone(zone(wait.timezone)).date())
        attention = due_now or remind or task["is_important"] or task["unread"]
        newest = incoming.get(task["thread_key"])
        since = max(task["received_at"], task["changed_at"] or task["received_at"])
        new_id = newest[1] if newest and newest[0] > since else None
        if ((preset == "attention" and not attention) or (preset == "waiting" and not wait)
                or (preset == "new_mail" and not new_id)):
            continue
        fields = dict(subject=task["subject"][:220], sender=task["sender"][:180], excerpt=task["preview"],
                      status=task["follow_up"], received_at=task["received_at"], important=task["is_important"],
                      unread=task["unread"], due_date=due, due_now=due_now,
                      waiting_until=wait.remind_on if wait else None, reminder_due=remind)
        rank = (due_now or remind, attention, task["activity_at"])
        matched.append((rank, task, fields, new_id))
    matched.sort(key=lambda item: item[0], reverse=True)
    sample = matched[:SAMPLE]
    new_ids = {mid for _, _, _, mid in sample if mid}
    replies = {}
    if new_ids:
        query = select(Email.id, Email.message_id, Email.raw_archive_path, Email.sender, Email.subject,
                       Email.received_at, func.substr(Email.body_text, 1, 240).label("excerpt")).where(
            Email.id.in_(new_ids), Email.archive_trashed_at.is_(None))
        replies = {row.id: row for row in await db.execute(query)}
        if new_ids != replies.keys():
            raise HTTPException(409, "Состав писем изменился. Повторите запрос.")
    sources, documents = [], []
    for number, (_, task, fields, mid) in enumerate(sample, 1):
        if mid:
            reply = replies[mid]
            fields["latest_incoming"] = dict(received_at=utc(reply.received_at), excerpt=reply.excerpt or "")
        # Bind a completion to this conversation and the exact evidence seen
        # by Hermes. Never include archive paths or local IDs in the prompt.
        evidence = None
        if preset == "completion" and task["archive_id"]:
            snapshot = [task["thread_key"], task["sender"], task["subject"], task["received_at"],
                        task["preview"], tuple(replies[mid]) if mid else None]
            evidence = sha256(json.dumps(snapshot, default=str).encode()).hexdigest()
        documents.append(dict(number=number, **fields))
        sources.append((task, mid, evidence))
    return len(active), len(matched), sources, documents


async def run_tasks(db, payload, report):
    await report("Проверяю активные задачи")
    active, matched, sources, documents = await _context(db, payload.preset)
    await db.rollback()  # No database connection is needed while awaiting the provider.
    result = dict(kind="tasks", active=active, matched=matched, partial=matched > len(documents),
                  sources=[], proposals=[], text="Подходящих активных задач нет.")
    if not documents:
        return result
    await report("Изучаю задачи")
    data = dict(mode=payload.preset, instruction=payload.instruction, tasks=documents,
                active=active, matched=matched, partial=result["partial"])
    text, limited = await archive_assist.complete([
        {"role": "system", "content": MODES[payload.preset] + PROMPT + SAFETY},
        {"role": "user", "content": json.dumps(data, ensure_ascii=False, default=str)},
    ], max_tokens=4096, timeout=180)
    try:
        if limited:
            raise ValueError
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.I | re.S)
        answer = Answer.model_validate_json(fenced[1] if fenced else text)
        seen = set()
        for item in answer.sources:
            if item.number in seen or item.number > len(sources) or (item.complete and payload.preset != "completion"):
                raise ValueError
            seen.add(item.number)
            # The provider sees only ordinals. All actionable identities come
            # from this job's private snapshot, never from model-supplied data.
            task, mid, evidence = sources[item.number - 1]
            location = {key: task[key] for key in ("archive_id", "folder", "uid_validity", "uid",
                                                    "subject", "follow_up", "version")}
            result["sources"].append(dict(number=item.number, task_id=task["key"], new_email_id=mid,
                                          reason=item.reason, **location))
            if item.complete:
                if evidence:
                    result["sources"][-1]["evidence_version"] = evidence
                result["proposals"].append(dict(task_id=task["key"], version=task["version"], reason=item.reason))
    except ValueError:
        raise HTTPException(502, "Не удалось проверить ответ Hermes по задачам. Повторите запрос.") from None
    result["text"] = answer.text
    return result


@router.post("/jobs", status_code=202)
async def submit(payload: Question, request: Request):
    context = {"scope": "tasks", "preset": payload.preset}
    return mail_chat_jobs.enqueue_temporary(mail_chat_jobs._owner(request), context, payload, run_tasks)


@router.post("/complete")
async def complete(payload: Confirmation, request: Request, db: AsyncSession = Depends(get_db)):
    if not payload.confirm:
        raise HTTPException(422, "Требуется подтверждение завершения задачи.")
    job = mail_chat_jobs.get_session_job(UUID(payload.job_id), request)
    if (job.status != "done" or job.context != {"scope": "tasks", "preset": "completion"}
            or not job.result or not any(p["task_id"] == payload.task_id and p["version"] == payload.version
                                       for p in job.result["proposals"])):
        raise HTTPException(409, "Нет такого предложения Hermes. Запросите проверку задач ещё раз.")
    source = next(item for item in job.result["sources"] if item["task_id"] == payload.task_id)
    task = dict(source, key=payload.task_id)
    if source["archive_id"] is None:
        completed = await flag_tasks.complete_if_current(db, task, payload.version)
    else:
        # Use the purge endpoint's lock order. Both archive scans and IDLE
        # imports can add replies without updating the task's flag version.
        async with archive_folder_lock.commit(), purge_lock:
            _, _, current, _ = await _context(db, "completion", only_archive_id=source["archive_id"])
            evidence = current[0][2] if current else None
            if not evidence or evidence != source.get("evidence_version"):
                raise HTTPException(409, "Переписка изменилась. Запросите проверку задач ещё раз.")
            completed = await flag_tasks.complete_if_current(db, task, payload.version)
    if not completed:
        raise HTTPException(409, "Задача изменилась. Обновите список задач.")
    return {"task_id": payload.task_id, "follow_up": "done"}
