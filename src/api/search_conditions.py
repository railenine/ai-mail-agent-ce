"""Translate a question into displayable filters. Never execute a model-proposed query."""

import re
from datetime import UTC, datetime, time, timedelta
from functools import cached_property
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import AfterValidator, Field, StringConstraints

from src.api.compose import Input


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("Invalid time zone") from None
    return value


def _line(value: str) -> str:
    if any(ord(c) < 32 or ord(c) == 127 or 0xd800 <= ord(c) <= 0xdfff for c in value):
        raise ValueError("Invalid search text")
    return value.strip()


Zone = Annotated[str, Field(min_length=1, max_length=128), AfterValidator(_timezone)]
Term = Annotated[str, Field(max_length=256), AfterValidator(_line)]
Period = Literal["", "today", "week"]


class Question(Input):
    phrase: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    timezone: Zone


class Proposal(Input):
    sender: Term
    text: Term
    period: Period
    clip: bool
    warning: Annotated[str, Field(max_length=500), AfterValidator(_line)]


class Conditions(Input):
    sender: Term = ""
    period: Period = ""
    clip: bool = False
    timezone: Zone

    @cached_property
    def window(self):
        # Freeze the day for the whole request (cursor check and SQL). Convert
        # local midnights separately so DST does not add or lose an hour.
        if not self.period:
            return None
        zone = ZoneInfo(self.timezone)
        today = datetime.now(zone).date()
        start = today - timedelta(days=6 if self.period == "week" else 0)
        return tuple(datetime.combine(d, time.min, zone).astimezone(UTC)
                     for d in (start, today + timedelta(days=1)))


PROMPT = """Разбери поле phrase как запрос к поиску в архиве. Верни только JSON вида
{"sender":"","text":"","period":"","clip":false,"warning":""}.
sender — одна подстрока имени отправителя или его адреса. Не угадывай адрес.
text — одна буквальная подстрока для поиска в теме, теле письма или адресах. Не включай
в неё команды поиска и слова, которые уже учтены в других полях. Не переводи артикулы.
period — "today" за сегодня, "week" за последние семь календарных дней включая сегодня,
или "" за любой период. clip — true только если нужны письма с вложениями.
Не выдумывай условий. Неподдерживаемые ограничения (другие периоды, поиск по файлам,
имя папки, получатель, отрицание, несколько альтернатив) не заменяй похожими.
Опиши пропущенные условия и неоднозначности кратко по-русски в warning, иначе оставь "".
Не ищи и не показывай сами письма."""


def proposal(answer: str) -> Proposal:
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", answer.strip(), re.I | re.S)
    try:
        result = Proposal.model_validate_json(fenced[1] if fenced else answer)
    except ValueError:
        raise HTTPException(502, "Не удалось разобрать запрос. Измените формулировку или задайте условия вручную.") from None
    if not (result.text or result.sender or result.period or result.clip or result.warning):
        result.warning = "Уточните запрос или задайте условия вручную."
    return result
