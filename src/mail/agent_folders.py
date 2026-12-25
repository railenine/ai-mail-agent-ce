"""Filters for agent folders: saved views over the archive."""

from email.utils import getaddresses

FIELDS = ("sender", "recipient", "subject", "text")
OPERATORS = ("contains", "equals")


def _addresses(values) -> list[str]:
    if isinstance(values, str):
        values = [values]
    return [address.casefold() for _, address in getaddresses(values or []) if address]


def _sender_addresses(sender: str) -> list[str]:
    # A mixed-width pair such as "Company(Office）" can make the parser
    # swallow the mailbox as an unterminated comment. Repair only the
    # display name of a single, unambiguous angle address.
    addresses = _addresses(sender)
    if addresses or not ("（" in sender or "）" in sender):
        return addresses
    name, sep, tail = sender.strip().partition("<")
    if not sep or not tail.endswith(">") or any(c in name for c in '@<>,;:"\\\r\n'):
        return []
    address = tail[:-1]
    if address.count("@") != 1 or any(c.isspace() or c in "<>" for c in address):
        return []
    repaired = name.replace("（", "(").replace("）", ")")
    if repaired == name or repaired.count("(") != repaired.count(")"):
        return []
    parsed = _addresses(repaired + "<" + tail)
    return parsed if parsed == [address.casefold()] else []


def _candidates(row, field: str) -> list[str]:
    if field == "sender":
        return _sender_addresses(row.sender or "") + [(row.sender or "").casefold()]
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
