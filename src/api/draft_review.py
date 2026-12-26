"""C2. Review one owner-confirmed draft version against its archived conversation."""
import json
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import archive_assist, compose_rewrite, context_analysis
from src.api.archive_assist import ArchiveId
from src.api.compose import Input, Version, require_owner_session
from src.api.mail_settings import private
from src.api.workspace import MoveFolderPath, MoveRoute
from src.db import ComposeDraft, get_db
from src.mail.message_marks import owner_key

router = APIRouter(prefix="/context", route_class=MoveRoute,
                   dependencies=[Depends(require_owner_session), Depends(private)])

PROMPT = (
    "Проверь на русском языке только текст draft как ответ в архивной переписке messages. "
    "Сравни цены с валютой, даты и время, артикулы, количества, выдели пропущенные вопросы "
    "к автору, на которые ещё не ответили. Не считай новым сроком старую цитату или предложение. "
    "Учитывай даты сообщений и последние подтверждения. Не переписывай письмо. Отделяй "
    "предположения от фактов, при partial не делай выводов о недоступной части переписки. "
    "Для каждого пункта приведи дословную непрерывную цитату из поля text источника "
    "на его языке (до 400 символов) и ID сообщения. Не добавляй ссылки в пояснение. "
    "Если источники противоречат друг другу, используй kind=conflict и процитируй оба письма. "
    "Верни только JSON вида "
    '{"items":[{"kind":"price","text":"Пояснение","token":"$10","expected":"$11",'
    '"sources":[{"id":123,"quote":"Price: $11"}]}]}. '
    "Виды kind: price, date, sku, quantity, question, conflict. Для первых четырёх видов "
    "token — точное ошибочное значение из draft, expected — значение из цитаты, оба без перефразирования. "
    "Для question и conflict оставь token и expected пустыми строками. Не придумывай замечания. "
    'Если нечего отметить, верни {"items":[]}. '
)


class Group(Input):
    thread_anchor: ArchiveId
    folder_path: MoveFolderPath | None = None
    agent_folder_id: ArchiveId | None = None

    @model_validator(mode="after")
    def one(self):
        if self.folder_path is not None and self.agent_folder_id is not None:
            raise ValueError("Choose one folder")
        return self


class Review(Version):
    draft_id: str = Field(min_length=1, max_length=36, pattern=r"^[a-zA-Z0-9-]+$")
    group: Group | None = None


Value = Annotated[str, StringConstraints(strip_whitespace=True, max_length=96, pattern=r"^[^\x00-\x1f\x7f]*$")]


class Item(context_analysis.Finding):
    kind: Literal["price", "date", "sku", "quantity", "question", "conflict"]
    token: Value = ""
    expected: Value = ""


def _whole(value, text, quote=None):
    """Reject fragments inside a number or code, even when the quote cuts it short."""
    # Quotes must be literal, but may be just a few digits of a longer price.
    # Require whole boundaries in every possible location of the quoted span.
    if quote is not None and (quote.count(value) != 1 or text.count(quote) != 1):
        return False
    if quote is None and text.count(value) != 1:
        return False
    start = text.index(quote) + quote.index(value) if quote is not None else text.index(value)
    end = start + len(value)
    # Include decimal separators, times, part numbers and grouped thousands.
    left, right = text[:start], text[end:]
    boundary = r"^(?:\w|[.,:/_+#\\\-‐‑‒–−]\w)"
    if re.match(boundary, left[::-1]) or re.match(boundary, right):
        return False
    if (value[0].isdigit() and re.search(r"\d[\s'’]$", left)
            or value[-1].isdigit() and re.match(r"[\s'’]\d", right)):
        return False
    return True


def _item(raw, documents, text):
    item = Item.model_validate(raw)
    section = "conflicts" if item.kind == "conflict" else "questions"
    verified = context_analysis._verified(item.model_dump(include={"text", "sources"}), section, documents)
    sources = verified["sources"]
    advisory = item.kind in {"question", "conflict"}
    if advisory:
        token = expected = ""
    else:
        token, expected = item.token, item.expected
        if (not token or token not in text or not expected or token == expected
                or not any(expected in source["quote"] for source in sources)):
            raise ValueError("Unverified values")
    replaceable = (not advisory and len(sources) == 1 and _whole(token, text)
                   and _whole(expected, documents[sources[0]["id"]]["text"], sources[0]["quote"]))
    return {**verified, "kind": item.kind, "token": token, "expected": expected, "replaceable": replaceable}


def _report(answer, documents, text):
    invalid = HTTPException(502, "Не удалось сверить замечания с письмами. Повторите проверку.")
    try:
        fenced = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", answer, re.I | re.S)
        items = json.loads(fenced[1] if fenced else answer)["items"]
        if not isinstance(items, list) or len(items) > 40:
            raise invalid
    except (ValueError, KeyError, TypeError, RecursionError):
        raise invalid from None
    findings = []
    for raw in items:
        try:
            findings.append(_item(raw, documents, text))
        except ValueError:
            continue
    if items and not findings:
        raise invalid
    rejected = len(items) - len(findings)
    # No one-click correction if the review itself is ambiguous. A value
    # appearing within another suggestion must never alter that suggestion.
    conflict = any(f["kind"] == "conflict" for f in findings)
    for row in findings:
        if row["replaceable"]:
            start = text.index(row["token"])
            end = start + len(row["token"])
            if conflict or rejected or any(
                other is not row and other["token"]
                and any(start < m.end() and m.start() < end for m in re.finditer(re.escape(other["token"]), text))
                for other in findings
            ):
                row["replaceable"] = False
    return findings, rejected


@router.post("/draft-review")
async def review(action: Review, request: Request, db: AsyncSession = Depends(get_db)):
    query = select(ComposeDraft.status, ComposeDraft.version).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.id == action.draft_id,
    )
    row = (await db.execute(query.add_columns(
        ComposeDraft.body, ComposeDraft.source_archive_id, ComposeDraft.mode,
    ))).one_or_none()
    if row is None:
        raise HTTPException(404, "Черновик не найден.")
    conflict = HTTPException(409, "Черновик изменился. Откройте проверку заново.")
    if row.status != "draft" or row.version != action.version:
        raise conflict
    source = row.source_archive_id
    if row.mode == "new" or not source:
        raise HTTPException(422, "Нет связанной переписки в архиве. Сверка доступна для ответов и пересылок.")
    text = compose_rewrite._editable(row.body)
    ids, partial = await archive_assist.member_ids(db, source, action.group or Group(thread_anchor=source))
    documents, incomplete = await context_analysis._documents(db, ids, source, set())
    partial = bool(partial or incomplete)
    payload = {"draft": text, "messages": list(documents.values()), "partial": partial}
    answer = await context_analysis.ask_context(request, PROMPT, payload)
    if (await db.execute(query)).one_or_none() != ("draft", action.version):
        raise conflict
    items, rejected = _report(answer, documents, text)
    return {"items": items, "partial": bool(partial or rejected), "unverified": rejected,
            "analysed": len(documents), "total": len(ids)}
