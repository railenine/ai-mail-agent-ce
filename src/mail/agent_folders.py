"""Filters for agent folders: saved views over the archive."""

from email.utils import getaddresses

FIELDS = ("sender", "recipient", "subject", "text")
OPERATORS = ("contains", "equals")


def _addresses(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    return [address.casefold() for _, address in getaddresses(values or []) if address]


def _candidates(row, field: str) -> list[str]:
    if field == "sender":
        return _addresses(row.sender) + [(row.sender or "").casefold()]
    if field == "recipient":
        return _addresses(row.recipients) + [str(value).casefold() for value in row.recipients or []]
    if field == "subject":
        return [(row.subject or "").casefold()]
    return [f"{row.subject or ''}\n{row.body_text or ''}".casefold()]


def rule_matches(row, rule: dict) -> bool:
    value = str(rule["value"]).strip().casefold()
    if not value:
        return False
    candidates = _candidates(row, rule["field"])
    if rule["operator"] == "equals":
        return value in candidates
    return any(value in candidate for candidate in candidates)


def folder_matches(row, match: str, rules: list[dict]) -> bool:
    if not rules:
        return False
    results = (rule_matches(row, rule) for rule in rules)
    return all(results) if match == "all" else any(results)
