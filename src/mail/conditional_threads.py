"""Ordered folder-specific conversation rules, with the original grouping for unassigned messages."""
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import UTC
from types import SimpleNamespace
from typing import Literal
import hashlib
import json
import hmac

from anyio import CapacityLimiter, to_thread
from sqlalchemy import case, func, select

from src.db import Email
from src.db.archive_models import FolderThreadSetting
from src.mail.agent_folders import rule_matches
from src.mail.archive_threads import HTML_CHARS, _html_text
from src.mail.message_marks import account_key
from src.config import settings


DETAIL_PAGE = 12
PageOrder = Literal["oldest", "newest"]
_html_workers = CapacityLimiter(2)


class ChangedPage(ValueError):
    pass


def date_key(stamp, uid):
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC), uid)


def detail_page(ids, anchor, cursor, revision, scope, order):
    """Page chronological IDs in the selected direction and reserve a slot for a distant anchor."""
    ordered = list(reversed(ids)) if order == "newest" else list(ids)
    if anchor not in ordered[:DETAIL_PAGE]:
        ordered.remove(anchor)
        ordered.insert(DETAIL_PAGE - 1, anchor)
    identity = json.dumps([scope, revision, anchor, order, ordered], separators=(",", ":")).encode()
    signature = hmac.digest(settings.secret_key.encode(), identity, "sha256").hex()[:32]
    start = 0
    if cursor:
        pos, sep, sig = cursor.partition(".")
        if (not sep or not pos.isascii() or not pos.isdigit() or len(pos) > 9
                or not sig.isascii() or not hmac.compare_digest(sig, signature)):
            raise ChangedPage
        start = int(pos)
        if not 0 < start < len(ordered) or start % DETAIL_PAGE:
            raise ChangedPage
    end = start + DETAIL_PAGE
    return ordered[start:end], f"{end}.{signature}" if end < len(ordered) else None


def page_messages(messages, ids):
    by_id = {message["archive_id"]: message for message in messages}
    return [by_id[i] for i in ids if i in by_id]


def setting_key(path=None, agent_id=None):
    return hashlib.sha256(json.dumps([account_key(), path, agent_id]).encode()).hexdigest()


async def setting(db, *, path=None, agent_id=None):
    return await db.get(FolderThreadSetting, setting_key(path, agent_id))


@dataclass(frozen=True)
class Branch:
    anchor: int
    ids: tuple
    name: str | None


class Branches:
    def __init__(self, branches, unreadable_html=0):
        self.ordered = branches
        self.by_id = {i: branch for branch in branches for i in branch.ids}
        self.unreadable_html = unreadable_html


def condition_matches(row, condition):
    if condition["field"] != "text":
        return rule_matches(row, condition)
    value = condition["value"].strip().casefold()
    body = (row.body_text or "").strip().casefold()
    return body == value if condition["operator"] == "equals" else value in body


def matches(row, rule):
    results = (condition_matches(row, condition) for condition in rule["filters"])
    return all(results) if rule["match"] == "all" else any(results)


def has_custom_view(config):
    return config is not None and (config.mode != "normal" or any(r.get("whole_thread") for r in config.rules))


async def partitions(db, mode, rules, ordinary, eligible, rows):
    """ordinary maps each message to its base conversation, eligible maps folder anchors to rows."""
    unreadable_html = 0
    if mode != "rules":
        rules = [r for r in rules if r.get("whole_thread")]
    if mode == "separate" and not rules:
        groups = [Branch(i, (i,), None) for i in eligible]
    else:
        labels = {}
        if rules:
            fields = {f["field"] for rule in rules for f in rule["filters"]}
            columns = [Email.id, Email.subject, Email.sender, Email.recipients]
            if "text" in fields:
                markup = case((func.nullif(Email.body_text, "").is_(None), func.substr(Email.body_html, 1, HTML_CHARS + 1)))
                columns.extend((Email.body_text, markup.label("markup")))
            stmt = select(*columns).where(Email.archive_trashed_at.is_(None))
            if len(rows) <= 500:
                stmt = stmt.where(Email.id.in_(rows))
            stream = await db.stream(stmt.execution_options(yield_per=4 if "text" in fields else 256))
            try:
                async for row in stream:
                    if row.id in rows:
                        if "text" in fields and row.markup:
                            if len(row.markup) > HTML_CHARS:
                                unreadable_html += 1
                            else:
                                visible, status = await to_thread.run_sync(_html_text, row.markup, limiter=_html_workers)
                                if status != "html_text":
                                    unreadable_html += 1
                                else:
                                    row = SimpleNamespace(id=row.id, sender=row.sender, subject=row.subject,
                                                          recipients=row.recipients, body_text=visible)
                        for label, rule in enumerate(rules):
                            if matches(row, rule):
                                labels[row.id] = label
                                break
            finally:
                await stream.close()
            # A confirmed link joins entire base conversations. An earlier explicit
            # rule still owns any messages it already claimed.
            branch_labels = {}
            for i, label in labels.items():
                if rules[label].get("whole_thread"):
                    root = ordinary[i][0]
                    branch_labels[root] = min(label, branch_labels.get(root, label))
            if branch_labels:
                for i in rows:
                    label = branch_labels.get(ordinary[i][0])
                    if label is not None:
                        labels[i] = min(label, labels.get(i, label))
        buckets = defaultdict(list)
        for i in rows:
            label = labels.get(i)
            key = ("rule", label) if label is not None else ("thread", i if mode == "separate" else ordinary[i][0])
            buckets[key].append(i)
        groups = []
        for (kind, key), ids in buckets.items():
            anchors = (i for i in ids if i in eligible)
            anchor = max(anchors, key=lambda i: (eligible[i].received_at, i), default=None)
            if anchor is not None:
                groups.append(Branch(anchor, tuple(ids), rules[key]["name"] if kind == "rule" else None))
    groups.sort(key=lambda group: (eligible[group.anchor].received_at, group.anchor), reverse=True)
    return Branches(groups, unreadable_html)


async def physical_view(db, index, folder, config, *, preview=False):
    if not config or not preview and not has_custom_view(config):
        return None
    cache = getattr(index, "folder_rule_views", None)
    if cache is None:
        cache = index.folder_rule_views = OrderedDict()
    key = folder.path, config.revision
    if not preview and key in cache:
        cache.move_to_end(key)
        return cache[key]
    ordinary = index.groups[folder.by_cargo]
    eligible = index.by_folder.get(folder.path, {})
    view = await partitions(db, config.mode, config.rules, ordinary, eligible, ordinary)
    if not preview:
        cache[key] = view
        if len(cache) > 6:
            cache.popitem(last=False)
    return view


def branch_revision(index, folder, branch, revision):
    # Read/favorite changes can patch an existing index in place. Include live base revisions.
    cargo = folder.by_cargo
    bases = {index.groups[cargo][i][0] for i in branch.ids}
    payload = (revision, branch.ids, sorted(index.revisions[cargo][i] for i in bases))
    return hashlib.blake2b(json.dumps(payload).encode(), digest_size=16).hexdigest()


def branch_partial(index, folder, branch):
    cargo = folder.by_cargo
    return any(index.groups[cargo][i][0] in index.partial[cargo] for i in branch.ids)
