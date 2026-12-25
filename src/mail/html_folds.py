"""Fold recognizable sections of already-sanitized mail without reserializing its body."""

import html
import re
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from html.parser import HTMLParser

from src.mail.chinese_quotes import ORIGINAL_DIVIDER, header_container, header_fields, original_messages
from src.mail.quote_hierarchy import QuotedMessage, link_quoted_messages, marked_paragraph_ranges, quote_identity
from src.mail.html_spacing import compact_spacing

_VOID = {"br", "hr", "col", "img", "source"}
_BREAK = {"br", "hr", "div", "p", "table", "tr", "blockquote", "li", "pre"}
_HEADER = re.compile(r"^(?:from|от|от кого)\s*:", re.I)
_SENT = re.compile(r"\n\s*(?:sent|date|отправлено|дата)\s*:", re.I)
_RECIPIENT = re.compile(r"\n\s*(?:to|subject|кому|тема)\s*:", re.I)
_ATTRIBUTION = re.compile(
    r"^(?:on .{1,350} wrote|.{1,350} (?:написал(?:а|\(а\))?|пишет|писал(?:а|\(а\))?)"
    r"(?:\s+\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\s+\d{1,2}:\d{2})?"
    r"|.{1,350}(?:写道|寫道))[:：]\s*$", re.I,
)
_DIVIDER = re.compile(r"^[-_=–—]{2,}\s*$")
_SIGNOFF = re.compile(
    r"^(?:с уважением|с наилучшими пожеланиями|best regards|kind regards|regards|sincerely|"
    r"此致(?:\s*敬[礼禮])?|敬[礼禮])\s*[,!.，。！]?\s*$", re.I,
)
_PHONE = re.compile(r"(?:\+\d[\d ()\-.]{6,}\d|(?:тел\.?|телефон|моб\.?|phone|mobile)\s*[:.]?\s*\d[\d ()\-.]{5,}\d)", re.I)
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w.-]{1,253}\.[a-z]{2,63}", re.I)
_BUSINESS = re.compile(r"\b(?:артикул|количество|цена|сумма|итого|sku|quantity|qty|unit price|subtotal)\b", re.I)
_NONSPACE = re.compile(r"\S")

# Only these vendor hints are admitted during cleaning. Strip them before display.
_HINTS = {"gmail_quote", "yahoo_quoted", "gmail_signature", "moz-signature", "moz-cite-prefix", "divrplyfwdmsg"}
_PRIVATE_ATTR = re.compile(r' (?:id|class)="(?:' + "|".join(sorted(_HINTS)) + r')"| href="#fold-(?:mail|phone)"')


def fold_hint(value):
    return next((token for token in value.lower().split() if token in _HINTS), None)


@dataclass(slots=True)
class _Block:
    tag: str
    hint: str | None
    parent: int
    start: int
    begin: int
    stop: int = 0
    end: int = 0


class _MailBlocks(HTMLParser):
    """Keep offsets into sanitized tokens and plain text; even deep mail uses no recursion."""

    def __init__(self, hide_media=False):
        super().__init__(convert_charrefs=False)
        self.parts = []
        self.words = []
        self.length = 0
        self.nodes = []
        self.parents = []
        self.contacts = defaultdict(list)
        self.hide_media = hide_media
        self.split_starts = {}
        self.split_ends = {}
        self.visuals = []
        self.media_depth = 0

    def _word(self, word):
        self.words.append(word)
        self.length += len(word)

    def handle_starttag(self, tag, attrs):
        if not self.media_depth and tag in {"img", "audio", "video", "table"}:
            self.visuals.append(len(self.parts))
        if self.hide_media and tag in {"img", "audio", "video", "source"}:
            self.parts.append("")
            if tag in {"audio", "video"}:
                self.media_depth += 1
            return
        if self.media_depth:
            return
        attrs = dict(attrs)
        if tag in _BREAK:
            self._word("\n")
        elif tag in {"td", "th"}:
            self._word(" ")
        if attrs.get("href") in {"#fold-phone", "#fold-mail"}:
            self.contacts[attrs["href"]].append(len(self.parts))
        if tag not in _VOID:
            hint = attrs.get("id") or attrs.get("class")
            self.nodes.append(_Block(tag, hint, self.parents[-1] if self.parents else -1, len(self.parts), self.length))
            self.parents.append(len(self.nodes) - 1)
        self.parts.append(_PRIVATE_ATTR.sub("", self.get_starttag_text()))

    def handle_endtag(self, tag):
        if self.media_depth:
            if tag in {"audio", "video"}:
                self.media_depth -= 1
            return
        self.parts.append(f"</{tag}>")
        if self.parents:
            node = self.nodes[self.parents.pop()]
            node.stop, node.end = len(self.parts), self.length
        if tag in _BREAK:
            self._word("\n")

    def handle_data(self, data):
        if self.media_depth:
            return
        self.parts.append(data)
        self._word(data)

    def handle_entityref(self, name):
        if self.media_depth:
            return
        entity = f"&{name};"
        self.parts.append(entity)
        self._word(html.unescape(entity))

    def handle_charref(self, name):
        self.handle_entityref("#" + name)


def _contains(positions, start, stop):
    i = bisect_left(positions, start)
    return i < len(positions) and positions[i] < stop


def _starts_history_header(text):
    return bool(_HEADER.match(text) and _SENT.search(text) and _RECIPIENT.search(text))


def _contact_signature(n, plain, contacts, named, table_headers, explicit):
    body = plain[n.begin:n.end]
    head = plain[max(0, n.begin - 300):n.begin].strip().splitlines()
    lines = [line.strip() for line in head if line.strip()]
    first_line = body.strip().split("\n", 1)[0].strip()
    signature = named or _SIGNOFF.fullmatch(first_line) or any(_SIGNOFF.fullmatch(line) for line in lines[-3:])
    if not signature and lines and _DIVIDER.fullmatch(lines[-1]):
        # A line above a business table is common. Require the contact
        # card's repeated telephone links and a mail action in this case.
        phones = contacts["#fold-phone"]
        signature = (bisect_left(phones, n.stop) - bisect_left(phones, n.start) >= 2 and
                     _contains(contacts["#fold-mail"], n.start, n.stop))
    if not signature or _contains(table_headers, n.start, n.stop) or _BUSINESS.search(body):
        return False
    next_text = _NONSPACE.search(plain, n.end)
    tail = plain[next_text.start():next_text.start() + 1600] if next_text else ""
    next_quote = bisect_left(explicit, n.end)
    at_boundary = next_text and next_quote < len(explicit) and explicit[next_quote] <= next_text.start()
    first = tail.split("\n", 1)[0].strip()
    if tail and not (at_boundary or _starts_history_header(tail) or _ATTRIBUTION.fullmatch(first) or ORIGINAL_DIVIDER.fullmatch(first)):
        return False
    phone = _contains(contacts["#fold-phone"], n.start, n.stop) or _PHONE.search(body)
    email = _contains(contacts["#fold-mail"], n.start, n.stop) or ("@" in body and _EMAIL.search(body))
    return bool(phone and email)


def _fold_ranges(mail, plain, links, *, translation=False):
    nodes = mail.nodes
    quotes = [n.start for n in nodes if n.tag == "blockquote"]
    table_headers = [n.start for n in nodes if n.tag in {"th", "thead"}]
    explicit = [n.begin for n in nodes if n.tag == "blockquote" or n.hint in {"gmail_quote", "yahoo_quoted", "divrplyfwdmsg"}]
    children = defaultdict(list)
    for n in nodes:
        children[n.parent].append(n.start)
    signed = set()
    in_table = set()
    confirmed, consumed = original_messages(mail, plain, _ATTRIBUTION, _SIGNOFF)
    ranges = marked_paragraph_ranges(mail, plain)
    headers = defaultdict(list)
    last_header_stop = -1
    sign_ends = []
    for i, n in enumerate(nodes):
        if n.tag == "table" or n.parent in in_table:
            in_table.add(i)
        if n.hint in {"gmail_signature", "moz-signature"} or n.parent in signed:
            signed.add(i)
        if n.tag == "blockquote":
            ranges.append((n.start, n.stop, "quote"))
        elif n.hint in {"gmail_quote", "yahoo_quoted"}:
            # Inline answers between explicit blockquotes must remain in sight.
            preview = plain[n.begin:min(n.end, n.begin + 1600)].strip()
            first = preview.split("\n", 1)[0].strip()
            if not _contains(quotes, n.start, n.stop) and (
                _ATTRIBUTION.fullmatch(first) or ORIGINAL_DIVIDER.fullmatch(first) or _starts_history_header(preview)
            ):
                ranges.append((n.start, n.stop, "quote"))
        elif (n.tag in {"div", "p"} and i not in in_table and n.start not in consumed
              and n.start >= last_header_stop and n.end - n.begin < 2400):
            header = plain[n.begin:n.end].strip()
            fields = header_fields(header)
            if (fields and "from" in fields and "date" in fields and fields.keys() & {"to", "subject"}
                    and (not translation or "subject" in fields or "@" in header or n.hint == "divrplyfwdmsg")
                    and (n.hint == "divrplyfwdmsg" or _HEADER.match(header))):
                scope, start = header_container(mail, plain, n, n)
                headers[scope].append((start, n, fields))
                last_header_stop = n.stop
            elif re.fullmatch(r"[-_]{2,}\s*(?:original message|исходное сообщение)\s*[-_]{2,}", header, re.I):
                headers[n.parent].append((n.start, n, {}))
                last_header_stop = n.stop
        elif n.tag == "table" and n.end - n.begin < 12000:
            if _contact_signature(n, plain, mail.contacts, i in signed, table_headers, explicit):
                ranges.append((n.start, n.stop, "signature"))
                sign_ends.append(n.end)

    sign_ends.sort()
    for parent, group in headers.items():
        for index, (start, n, fields) in enumerate(group):
            siblings = children[parent]
            remaining = len(siblings) - bisect_left(siblings, start) - 1
            stop = nodes[parent].stop - 1 if parent >= 0 else len(mail.parts)
            if index + 1 < len(group):
                stop = group[index + 1][0]
            before = bisect_left(sign_ends, n.begin + 1) - 1
            follows_signature = before >= 0 and not _NONSPACE.search(plain, sign_ends[before], n.begin)
            title, date = fields.get("subject", ""), fields.get("date", "")
            sender, recipient = fields.get("from", ""), fields.get("to", "")
            # A pasted contact block or a business paragraph can resemble a
            # partial header. Only this weaker case needs the narrow fallback.
            complete = title and recipient and (_EMAIL.search(sender) or _EMAIL.search(recipient))
            if (not translation and not complete and remaining > 1 and n.hint != "divrplyfwdmsg"
                    and not follows_signature and len(group) == 1):
                start, stop = n.start, n.stop
            if title and date:
                identity = quote_identity(title, date, sender, recipient)
                confirmed.append(QuotedMessage(start, stop, *identity, None))
            else:
                ranges.append((start, stop, "quote"))
    confirmed.sort(key=lambda message: message.start)
    ranges.extend(link_quoted_messages(confirmed, mail.parts, links))
    return ranges


def authored_html_text(sanitized):
    """Reuse the reader's fold detection; leave a quote boundary for attribution lines."""
    mail = _MailBlocks(hide_media=True)
    mail.feed(sanitized)
    mail.close()
    ranges = _fold_ranges(mail, "".join(mail.words), {}, translation=True)
    quotes = [n.start for n in mail.nodes if n.tag == "blockquote"]
    for node in mail.nodes:
        if node.hint in {"gmail_signature", "moz-signature"}:
            ranges.append((node.start, node.stop, "signature"))
        elif node.hint in {"gmail_quote", "yahoo_quoted"} and not _contains(quotes, node.start, node.stop):
            ranges.append((node.start, node.stop, "quote"))
    # Ranges may nest, including split paragraphs and linked originals.
    cursor = 0
    output = []
    def append_until(stop):
        for token in mail.parts[cursor:stop]:
            if token.startswith("<"):
                tag = token.split(" ", 1)[0].strip("</>")
                if tag in _BREAK or tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                    output.append("\n")
                elif tag in {"td", "th"} and token.startswith("</"):
                    output.append("\t")
            elif token.startswith("&"):
                output.append(html.unescape(token))
            else:
                output.append(token)

    for start, stop, _ in sorted(ranges):
        if start >= cursor:
            append_until(start)
            output.append("\n>\n")
        cursor = max(cursor, stop)
    append_until(len(mail.parts))
    return "".join(output)


def fold_mail_html(sanitized, *, hide_media=False):
    parser = _MailBlocks(hide_media)
    parser.feed(sanitized)
    parser.close()
    links = {}
    ranges = _fold_ranges(parser, "".join(parser.words), links)
    compact_spacing(parser.parts, parser.nodes)
    starts = defaultdict(list)
    ends = defaultdict(list)
    enclosing = []
    for start, stop, kind in sorted(ranges, key=lambda span: (span[0], -span[1])):
        while enclosing and enclosing[-1][1] <= start:
            enclosing.pop()
        if enclosing and (stop > enclosing[-1][1] or kind == enclosing[-1][2] == "signature"):
            continue
        enclosing.append((start, stop, kind))
        label = "Цитата предыдущих писем" if kind == "quote" else "Подпись и контакты"
        attributes = ""
        if kind == "quote" and start in links:
            owner, depth = links[start]
            attributes = f' data-mail-quote-id="{start+1}"'
            if owner is not None:
                attributes += f' data-mail-quote-parent="{owner+1}" data-mail-quote-depth="{depth}" hidden'
        close, reopen = parser.split_starts.get(start, ("", "")) if kind == "quote" else ("", "")
        starts[start].append(f'{close}<details class="mail-{kind}"{attributes}><summary>{label}</summary>{reopen}')
        close, reopen = parser.split_ends.get((start, stop), ("", ""))
        ends[stop].append(close + "</details>" + reopen)
    return "".join("".join(reversed(ends.get(i, ()))) + "".join(starts.get(i, ())) + token
                   for i, token in enumerate(parser.parts)) + "".join(reversed(ends.get(len(parser.parts), ())))
