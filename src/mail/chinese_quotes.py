"""Identify the complete contents of pasted original messages from localized headers."""

import html
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict

from src.mail.quote_hierarchy import QuotedMessage, quote_identity


ORIGINAL_DIVIDER = re.compile(
    r"[-_=–—]{2,}\s*(?:原始[邮郵]件|original message|forwarded message|"
    r"исходное (?:сообщение|письмо)|пересылаемое сообщение)\s*[-_=–—]{2,}", re.I,
)
_FIELD = re.compile(r"^([^:：]{1,24})[:：]\s*(\S.*)$")
_NAMES = {
    "发件人": "from", "發件人": "from", "寄件人": "from",
    "收件人": "to", "主题": "subject", "主題": "subject", "主旨": "subject",
    "日期": "date", "时间": "date", "時間": "date", "发送时间": "date",
    "發送時間": "date", "发送日期": "date", "發送日期": "date", "寄件日期": "date",
    "发件时间": "date", "發件時間": "date", "抄送": "cc", "抄送人": "cc", "副本": "cc", "密送": "bcc",
    "from": "from", "to": "to", "sent": "date", "date": "date", "subject": "subject",
    "cc": "cc", "bcc": "bcc", "от": "from", "откого": "from", "отправитель": "from",
    "кому": "to", "дата": "date", "отправлено": "date", "тема": "subject",
    "копия": "cc", "скрытаякопия": "bcc",
}
_ADDRESS = re.compile(r"[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+")
_REQUIRED = {"from", "to", "subject", "date"}
_NONSPACE = re.compile(r"\S")
_PRESERVE_LINES = re.compile(r"white-space\s*:\s*(?:pre\b|break-spaces\b)", re.I)


def header_fields(text):
    """Read each field in its own language; the body and separator can use others."""
    fields = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _FIELD.fullmatch(line.strip())
        if not match:
            return None
        name = _NAMES.get("".join(match[1].casefold().split()))
        if not name:
            return None
        fields[name] = match[2]
    return fields


def _wrapped_header(mail, node):
    """Word/Outlook wraps long values in the source but separates fields with br."""
    if node.tag != "p" or node.stop - node.start > 512:
        return None
    if bisect_left(mail.visuals, node.start) != bisect_left(mail.visuals, node.stop):
        return None
    ancestor = node
    while True:
        if _PRESERVE_LINES.search(mail.parts[ancestor.start]):
            return None
        if ancestor.parent < 0:
            break
        ancestor = mail.nodes[ancestor.parent]
    lines = [[]]
    for token in mail.parts[node.start + 1:node.stop - 1]:
        if token == "<br>":
            lines.append([])
        elif token.startswith("<"):
            if not re.match(r"</?(?:span|a|b|strong|i|em)(?: |>)", token) or _PRESERVE_LINES.search(token):
                return None
        else:
            lines[-1].append(html.unescape(token))
    if len(lines) < 4:
        return None
    values = []
    for parts in lines:
        line = "".join(parts).strip()
        if not line:
            continue
        if "\n" in line or "\r" in line:
            name = re.split("[:：]", line, maxsplit=1)[0].strip().casefold()
            if _NAMES.get(name) not in {"from", "to", "cc", "bcc"}:
                return None
            line = " ".join(line.splitlines())
        values.append(line)
    if values and re.fullmatch(r"Importance\s*:\s*(?:high|normal|low)", values[-1], re.I):
        values.pop()
    fields = header_fields("\n".join(values))
    if fields and fields.keys() >= _REQUIRED and _ADDRESS.search(fields["from"]):
        return fields
    return None


def _header_after(marker, siblings, sibling_starts, plain, initial=None):
    cursor = bisect_right(sibling_starts, marker.start)
    end = marker.end
    fields = dict(initial or {})
    if fields.keys() >= _REQUIRED and _ADDRESS.search(fields["from"]):
        return marker, fields
    for node in siblings[cursor:cursor + 16]:
        if node.tag not in {"div", "p"} or node.end - marker.end > 3200:
            break
        if _NONSPACE.search(plain, end, node.begin):
            break
        labels = header_fields(plain[node.begin:node.end])
        if labels is None:
            break
        fields.update(labels)
        end = node.end
        if fields.keys() >= _REQUIRED and _ADDRESS.search(fields["from"]):
            return node, fields
    return None


def header_container(mail, plain, marker, header):
    """Some editors put just the divider and fields in one or more layout divs."""
    start = marker.start
    parent_index = marker.parent
    while parent_index >= 0:
        parent = mail.nodes[parent_index]
        if (parent.tag != "div" or _NONSPACE.search(plain, parent.begin, marker.begin)
                or _NONSPACE.search(plain, header.end, parent.end)
                or bisect_left(mail.visuals, parent.start) != bisect_left(mail.visuals, marker.start)
                or bisect_left(mail.visuals, header.stop) != bisect_left(mail.visuals, parent.stop)):
            break
        start = parent.start
        parent_index = parent.parent
    return parent_index, start


def _inline_breaks(children, plain, signatures):
    """Native cite/reply/cite sequences delimit clearly interleaved answers."""
    result = []
    signature_starts = [node.begin for node in signatures]
    for group in children.values():
        quotes = [i for i, node in enumerate(group) if node.tag == "blockquote"
                  and _NONSPACE.search(plain, node.begin, node.end)]
        for current, following in zip(quotes, quotes[1:]):
            node = group[current]
            if _NONSPACE.search(plain, node.end, group[following].begin):
                result.append(node)
                break
        # A Thunderbird inline reply after an attributed quote can have a
        # working table and a comment just before that quote as well.
        for pos in quotes:
            if pos == 0 or group[pos - 1].hint != "moz-cite-prefix":
                continue
            end = group[pos].end
            last = group[-1].end
            si = bisect_left(signature_starts, end)
            if si < len(signatures):
                signature = signatures[si]
                # The imported author's own closing signature can follow a
                # nested quotation. It is not an interleaved current answer.
                if (signature.end <= last and plain[end:signature.begin].strip() in {"", "--"}
                        and not _NONSPACE.search(plain, signature.end, last)):
                    continue
            if _NONSPACE.search(plain, end, last):
                cut = group[pos]
                before = pos - 2
                while before >= 0 and group[before].tag == "p":
                    before -= 1
                if before >= 0 and group[before].tag == "table":
                    cut = group[before]
                result.append(cut)
                break
    return sorted(result, key=lambda node: node.start)


def _trim_inline(mail, start, stop, scope, cut):
    if cut is None or cut.start >= stop:
        return stop
    # Closing a details inside a layout div opened inside the details would
    # be invalid HTML. Split only transparent divs and retain their styling.
    current = cut.parent
    split = []
    while current != scope:
        if current < 0 or mail.nodes[current].tag != "div":
            return stop
        ancestor = mail.nodes[current]
        if ancestor.start < start:
            return stop
        split.append(mail.parts[ancestor.start])
        current = ancestor.parent
    if split:
        mail.split_ends[start, cut.start] = ("</div>" * len(split), "".join(reversed(split)))
    return cut.start


def _dangling_attribution(mail, plain, scope, marker, header, attribution, signoff):
    """Recognize a quoted author's introduction split from the reply it introduces.

    Some editors close several layout divs immediately after "On ... wrote:"
    and put the rest of the original in outer siblings. Restrict promotion to
    a top-posted original after the current author's completed contact signature.
    """
    if scope < 0:
        return False
    node = mail.nodes[scope]
    if node.tag != "div":
        return False
    tail = plain[max(header.end, node.end - 600):node.end].strip().splitlines()
    if not tail:
        return False
    last = " ".join(tail[-1].split())
    if not attribution.fullmatch(last) or not re.search(r"\d{1,4}[./:年-]\d{1,2}", last):
        return False
    preceding = plain[max(0, marker.begin - 3000):marker.begin]
    lines = [line.strip() for line in preceding.splitlines() if line.strip()][-20:]
    for i, line in enumerate(lines):
        if signoff.fullmatch(line) or line == "--":
            contacts = " ".join(lines[i + 1:])
            if _ADDRESS.search(contacts) or re.search(r"\+\d[\d ().-]{6,}\d", contacts):
                return True
    return False


def original_messages(mail, plain, attribution, signoff):
    """The divider plus header starts an original, including its body and signature.

    The position of the next divider at this level, or the end of the enclosing
    element, bounds it. A table, another language or an explicit nested quote
    inside that region belongs to the old message and cannot end it.
    """
    children = defaultdict(list)
    markers = defaultdict(list)
    by_scope = defaultdict(list)
    in_table = set()
    for index, node in enumerate(mail.nodes):
        children[node.parent].append(node)
        if node.tag == "table" or node.parent in in_table:
            in_table.add(index)
        if node.tag not in {"div", "p"} or index in in_table or node.end - node.begin > 2400:
            continue
        label = plain[node.begin:node.end].strip()
        if len(label) <= 100 and ORIGINAL_DIVIDER.fullmatch(label):
            markers[node.parent].append((node, None))
        elif label and (":" in label or "：" in label):
            fields = header_fields(label)
            if fields is None and "@" in label:
                fields = _wrapped_header(mail, node)
            if fields and next(iter(fields)) == "from" and _ADDRESS.search(fields["from"]):
                markers[node.parent].append((node, fields))
    signatures = [node for node in mail.nodes if node.hint in {'moz-signature', 'gmail_signature'}]
    breaks = _inline_breaks(children, plain, signatures)
    break_starts = [node.start for node in breaks]
    marker_starts = []
    messages = []
    consumed = set()
    for parent_index, group in markers.items():
        parent = mail.nodes[parent_index] if parent_index >= 0 else None
        if parent and parent.tag not in {"div", "blockquote"}:
            continue
        siblings = children[parent_index]
        starts = [node.start for node in siblings]
        for marker, initial in group:
            if marker.start in consumed:
                continue
            result = _header_after(marker, siblings, starts, plain, initial)
            if result:
                header, fields = result
                scope, start = header_container(mail, plain, marker, header)
                continued = False
                split = []
                while _dangling_attribution(mail, plain, scope, marker, header, attribution, signoff):
                    continued = True
                    node = mail.nodes[scope]
                    if split or _NONSPACE.search(plain, node.begin, marker.begin):
                        # Current text and the beginning of the history share a
                        # layout div; only its history continues in outer siblings.
                        split.append(mail.parts[node.start])
                    else:
                        start = node.start
                    scope = node.parent
                if split:
                    mail.split_starts[start] = ("</div>" * len(split), "".join(reversed(split)))
                by_scope[scope].append((start, marker, fields, continued))
                consumed.update(range(marker.start, header.stop))
                marker_starts.append(marker.start)
    marker_starts.sort()
    for scope, originals in by_scope.items():
        parent = mail.nodes[scope] if scope >= 0 else None
        originals.sort(key=lambda row: row[0])
        for index, (start, marker, fields, continued) in enumerate(originals):
            last = index + 1 == len(originals)
            stop = (parent.stop - 1 if parent else len(mail.parts)) if last else originals[index + 1][0]
            # A deeper original is already historical; an inline answer
            # inside it belongs to its author, not the current author.
            bi = bisect_right(break_starts, marker.start)
            mi = bisect_right(marker_starts, marker.start)
            cut = breaks[bi] if bi < len(breaks) else None
            if not continued and cut and (mi == len(marker_starts) or cut.start < marker_starts[mi]):
                stop = _trim_inline(mail, start, stop, scope, cut)
            wrapper = parent if (last and parent and stop == parent.stop - 1 and
                                 not _NONSPACE.search(plain, parent.begin, marker.begin)) else None
            identity = quote_identity(*(fields.get(key, "") for key in ("subject", "date", "from", "to")))
            messages.append(QuotedMessage(start, stop, *identity, wrapper))
    return messages, consumed
