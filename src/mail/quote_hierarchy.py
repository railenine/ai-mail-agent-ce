"""Reconstruct flattened reply chains without moving unrelated parts of the letter."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.mail.html_folds import _Block


_REPLY = re.compile(r"^(?:(?:re|fw|fwd|答复|答覆|回复|回覆|转发|轉寄|轉發)\s*[:：]\s*)+", re.I)
_STAMP = re.compile(
    r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?"
    r"(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*(Z|[+-]\d{2}:?\d{2})?", re.I,
)
_DAY_FIRST = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?=\s|$)")
_ADDRESS = re.compile(r"[\w.+-]{1,64}@[\w.-]{1,253}\.[a-z]{2,63}", re.I)
_DATED_TITLE = re.compile(r"(.+\S)\s+(\d{1,2})/(\d{1,2})/(\d{4})")
_QUOTE_PREFIX = re.compile(r"[ \t\xa0]*((?:>[ \t\xa0]*){1,64})(?![ \t\xa0]*>)(?=[^\s=])")


@dataclass(slots=True)
class QuotedMessage:
    start: int
    stop: int
    subject: str
    sent_at: datetime | None
    participants: frozenset[str]
    # A complete wrapper can be grouped with consecutive sibling wrappers.
    # An unbounded header can only gain a logical parent in the reader.
    wrapper: "_Block | None"


def quote_identity(subject, date, sender, recipient):
    canonical = _DAY_FIRST.sub(r"\3-\2-\1", date.strip(), count=1)
    match = _STAMP.fullmatch(canonical)
    try:
        if match:
            stamp = datetime(*(int(value or 0) for value in match.groups()[:6]))
            offset = match[7]
            if offset:
                if offset.upper() != "Z" and int(offset[-2:]) >= 60:
                    return "", None, frozenset()
                minutes = 0 if offset.upper() == "Z" else int(offset[1:3]) * 60 + int(offset[-2:])
                stamp = stamp.replace(tzinfo=timezone(timedelta(minutes=-minutes if offset[0] == "-" else minutes)))
        else:
            stamp = parsedate_to_datetime(date)
    except (ValueError, TypeError, OverflowError):
        return "", None, frozenset()
    title = _REPLY.sub("", " ".join(subject.split())).strip().casefold()
    participants = frozenset(_ADDRESS.findall((sender + " " + recipient).casefold()))
    return title, stamp, participants


def link_quoted_messages(messages, parts, links):
    """Return laminar HTML ranges and parent IDs for discontinuous quotations."""
    # The source order is preserved even where an inline answer or live table
    # interrupts a history. Only physically contiguous complete originals can
    # be put inside one another using a single HTML range.
    ancestors = []
    parents = []
    depths = []
    dated_series = _dated_series(messages)
    for i, current in enumerate(messages):
        while ancestors:
            previous = messages[ancestors[-1]]
            same_series = dated_series.get(i) is not None and dated_series.get(i) == dated_series.get(ancestors[-1])
            if not current.subject or (current.subject != previous.subject and not same_series):
                ancestors.clear()
                break
            if (len(current.participants) >= 2 and len(previous.participants) >= 2 and
                    current.participants.isdisjoint(previous.participants)):
                ancestors.clear()
                break
            if (current.sent_at.tzinfo is None) != (previous.sent_at.tzinfo is None):
                ancestors.clear()
                break
            if current.sent_at < previous.sent_at:
                break
            ancestors.pop()
        parent = ancestors[-1] if ancestors else None
        parents.append(parent)
        depths.append(1 if parent is None else depths[parent] + 1)
        ancestors.append(i)

    for i in range(len(messages) - 1, 0, -1):
        parent_index = parents[i]
        if parent_index is None:
            continue
        parent = messages[parent_index]
        child = messages[i]
        if parent.start <= child.start and child.stop <= parent.stop:
            continue
        a, b = parent.wrapper, child.wrapper
        if parent_index != i - 1:
            continue
        if parent.stop == child.start:
            parent.stop = child.stop
        elif (a and b and a.parent == b.parent and a.stop <= b.start
              and not "".join(parts[a.stop:b.start]).strip()):
            parent.start = a.start
            parent.stop = max(b.stop, child.stop)
            child.start = b.start
            child.stop = max(b.stop, child.stop)
    for i, current in enumerate(messages):
        pi = parents[i]
        if pi is None:
            continue
        parent = messages[pi]
        if parent.start <= current.start and current.stop <= parent.stop:
            continue
        links.setdefault(parent.start, (None, depths[pi]))
        links[current.start] = (parent.start, depths[i])
    return [(m.start, m.stop, "quote") for m in messages]


def _dated_series(messages):
    """Some reply chains use the same report title with its calendar day appended."""
    series = {}
    run_start = 0
    last_base = ""
    last_day = None
    for i, current in enumerate(messages):
        match = _DATED_TITLE.fullmatch(current.subject)
        day = None
        if match and len(match[1]) >= 6:
            try:
                day = datetime(int(match[4]), int(match[3]), int(match[2])).date()
            except ValueError:
                pass
        if day is None or abs((day - current.sent_at.date()).days) > 7:
            last_base = ""
            continue
        if (match[1] != last_base or day >= last_day or
                len(current.participants.intersection(messages[i - 1].participants)) < 2 or
                (current.sent_at.tzinfo is None) != (messages[i - 1].sent_at.tzinfo is None) or
                current.sent_at >= messages[i - 1].sent_at):
            run_start = i
        last_base, last_day = match[1], day
        if i - run_start == 2:
            series.update((index, run_start) for index in range(run_start, i + 1))
        elif i - run_start > 2:
            series[i] = run_start
    return series


def marked_paragraph_ranges(mail, plain):
    """Quoted rich-text paragraphs can carry literal '>' rather than a blockquote."""
    if ">" not in plain:
        return []
    runs = {}
    ranges = []
    excluded = set()
    processed_until = -1
    for i, node in enumerate(mail.nodes):
        if node.tag in {"pre", "code", "table", "ul", "ol"} or node.parent in excluded:
            excluded.add(i)
            continue
        if node.tag not in {"p", "div"} or node.start < processed_until:
            continue
        # A wrapper around other paragraphs must not consume their depth.
        if i + 1 < len(mail.nodes) and mail.nodes[i + 1].start < node.stop and mail.nodes[i + 1].tag in {"p", "div"}:
            continue
        match = _QUOTE_PREFIX.match(plain, node.begin, node.end)
        if not match or (match[1].count(">") == 1 and plain[match.end()].isdigit()):
            continue
        # Do not group a paragraph containing a line break: the next line may
        # be a current inline answer. In that case keep the whole block visible.
        if "\n" in plain[node.begin:node.end]:
            continue
        depth = match[1].count(">")
        previous, levels = runs.get(node.parent, (node.start, []))
        if any(part.strip() for part in mail.parts[previous:node.start]):
            ranges.extend((start, previous, "quote") for _, start in levels)
            levels = []
        while levels and levels[-1][0] > depth:
            ranges.append((levels.pop()[1], previous, "quote"))
        if not levels or levels[-1][0] < depth:
            levels.append((depth, node.start))
        runs[node.parent] = (node.stop, levels)
        processed_until = node.stop
    for stop, levels in runs.values():
        ranges.extend((start, stop, "quote") for _, start in levels)
    return ranges
