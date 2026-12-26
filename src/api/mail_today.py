"""D7: a read-only local dashboard. Model access requires a separate explicit request."""

from datetime import UTC, datetime, timedelta
import json
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import context_analysis
from src.api.compose import require_owner_session
from src.api.followup import utc, zone as timezone
from src.api.mail_settings import private
from src.api.workspace import MoveRoute
from src.db import Email, MailPlan, ReplyWait, get_db
from src.mail.message_marks import owner_key

router = APIRouter(prefix="/context", route_class=MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])

Group = Literal["tasks", "late", "mail", "wait"]
Zone = Annotated[str, Query(min_length=1, max_length=80)]
PAGE = 25
SAMPLE = 12
AVAILABLE = (Email.raw_archive_path.is_not(None), Email.archive_trashed_at.is_(None))


def _now():
    return datetime.now(UTC)


async def _agenda(db, now, local):
    """Match the task desk's calendar comparison, including await-reply dates.

    Only look up active plans. Do not fetch bodies, reconcile waits, mark
    messages or open IMAP just because the user opens Today.
    """
    owner = owner_key()
    sets = {"tasks": {}, "late": {}, "wait": {}}
    days = {}

    def add(row, due, name, label):
        if name not in days:
            days[name] = now.astimezone(timezone(name) if name else local).date()
        if due <= days[name] and row.follow_up in ("todo", "in_progress"):
            group = "late" if due < days[name] else "tasks"
            sets[group].setdefault(row.id, {
                "id": row.id, "subject": row.subject or "Без темы",
                "detail": f"{label} · {due:%d.%m.%Y} · {row.sender}",
            })

    fields = (Email.id, Email.subject, Email.sender, Email.follow_up)
    plans = select(*fields, MailPlan.due_date, MailPlan.timezone).join(
        MailPlan, MailPlan.email_id == Email.id
    ).where(*AVAILABLE, MailPlan.owner == owner, MailPlan.due_date.is_not(None),
            Email.follow_up.in_(("todo", "in_progress"))).order_by(MailPlan.due_date, Email.id)
    for row in await db.execute(plans):
        add(row, row.due_date, row.timezone, "Срок")

    waiting = select(*fields, ReplyWait.recipient, ReplyWait.remind_on, ReplyWait.timezone,
                     ReplyWait.message_id).select_from(ReplyWait).outerjoin(
        Email, Email.id == ReplyWait.email_id
    ).where(ReplyWait.owner == owner, ReplyWait.ended_at.is_(None),
            Email.archive_trashed_at.is_(None),
            ReplyWait.email_id.is_(None) | Email.raw_archive_path.is_not(None)).order_by(ReplyWait.remind_on, ReplyWait.message_id)
    for row in await db.execute(waiting):
        sets["wait"][row.message_id] = {
            "id": row.id, "subject": row.subject or "Отправленное письмо",
            "detail": f"{row.recipient} · напомнить {row.remind_on:%d.%m.%Y}",
        }
        if row.id:
            add(row, row.remind_on, row.timezone, "Напомнить об ответе")
    return {key: list(group.values()) for key, group in sets.items()}


async def _snapshot(db, name, group=None, offset=0, *, summary=False):
    local = timezone(name)
    now = _now()
    start = now.astimezone(local).replace(hour=0, minute=0, second=0, microsecond=0)
    # Convert the two local midnights separately on daylight-saving transitions.
    filters = (*AVAILABLE, Email.received_at >= start.astimezone(UTC),
               Email.received_at < (start + timedelta(days=1)).astimezone(UTC))
    sets = await _agenda(db, now, local)
    counts = {key: len(rows) for key, rows in sets.items()}
    counts["mail"] = await db.scalar(select(func.count(Email.id)).where(*filters))
    data = {"date": start.date().isoformat(), "zone": name, "counts": counts}
    if summary or group == "mail":
        mail = select(Email.id, Email.subject, Email.sender, Email.received_at).where(*filters).order_by(
            Email.received_at.desc(), Email.id.desc()).offset(offset).limit(SAMPLE if summary else PAGE)
        sets["mail"] = [
            {"id": row.id, "subject": row.subject or "Без темы",
             "detail": f"{utc(row.received_at).astimezone(local):%H:%M} · {row.sender}"}
            for row in await db.execute(mail)
        ]
    if summary:
        return data, {key: rows[:SAMPLE] for key, rows in sets.items()}
    if group:
        data["items"] = sets[group] if group == "mail" else sets[group][offset:offset + PAGE]
        data["more"] = bool(data["items"] and offset + len(data["items"]) < counts[group])
    return data


@router.get("/today")
async def today(zone: Zone, group: Group | None = None, offset: int = Query(0, ge=0, le=2147483647),
                db: AsyncSession = Depends(get_db)):
    return await _snapshot(db, zone, group, offset)


PROMPT = (
    "Составь короткую ежедневную сводку рабочего архива на русском. В groups обозначены задачи на сегодня "
    "(tasks), просроченные задачи (late), письма за сегодня (mail), ожидания ответа (wait). "
    "В facts выдели изменения условий, решения и прямо заданные вопросы, в assumptions только возможные "
    "последствия или вопросы для уточнения. Не делай выводов на основании отсутствия ответа и не назначай "
    "приоритеты. Не утверждай, что видел всю историю. Каждую мысль подкрепи ID письма и непрерывной "
    "дословной цитатой из его text на языке оригинала длиной до 400 знаков. "
    'Верни только JSON {"facts":[{"text":"вывод","sources":[{"id":123,"quote":"цитата"}]}],'
    '"assumptions":[]} с двумя массивами одного формата. До шести пунктов в каждом. '
    "Без подтверждений оставляй массив пустым. "
)


def _report(answer, documents):
    try:
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", answer, re.I | re.S)
        raw = json.loads(fenced[1] if fenced else answer)
        if not isinstance(raw, dict) or set(raw) != {"facts", "assumptions"} or any(
                not isinstance(v, list) or len(v) > 24 for v in raw.values()):
            raise ValueError
    except (ValueError, RecursionError):
        raise HTTPException(502, "Не удалось разобрать ежедневную сводку. Повторите запрос.") from None
    report = {"facts": [], "assumptions": []}
    rejected = 0
    for key, entries in raw.items():
        for entry in entries:
            try:
                report[key].append(context_analysis._verified(entry, key, documents))
            except ValueError:
                rejected += 1
    if rejected and not any(report.values()):
        raise HTTPException(502, "Не удалось подтвердить сводку цитатами. Повторите запрос.")
    return report, rejected


@router.post("/today/summary")
async def summary(zone: Zone, request: Request, db: AsyncSession = Depends(get_db)):
    from src.api.context_analysis import ask_context

    data, sets = await _snapshot(db, zone, summary=True)
    groups = {}
    partial = False
    for key, rows in sets.items():
        for row in rows:
            if row["id"]:
                groups.setdefault(row["id"], []).append(key)
        partial |= len(rows) < data["counts"][key] or any(not row["id"] for row in rows)
    result = dict(data, partial=partial, facts=[], assumptions=[], analysed=0, unverified=0)
    if not groups:
        return result
    documents, incomplete = await context_analysis._documents(db, list(groups), next(iter(groups)), set())
    payload = {"date": data["date"], "zone": zone, "partial": partial or incomplete,
               "messages": [dict(doc, groups=groups[mid]) for mid, doc in documents.items()]}
    answer = await ask_context(request, PROMPT, payload)
    report, rejected = _report(answer, documents)
    # Resolve tab titles from the archive, never from the model's claims.
    subjects = {row["id"]: row["subject"] for rows in sets.values() for row in rows}
    for section in report.values():
        for finding in section:
            for source in finding["sources"]:
                source["subject"] = subjects[source["id"]]
    return dict(result, **report, analysed=len(documents), partial=bool(partial or incomplete or rejected),
                unverified=rejected)
