"""Select the author's contribution before splitting a letter into translation batches."""
import re

from src.mail.chinese_quotes import ORIGINAL_DIVIDER, header_fields
from src.mail.html_folds import _ATTRIBUTION, _SIGNOFF
from src.mail.html_preview import translation_html_text

_DATED = re.compile(r"@|\b\d{4}\b|\d{1,2}[./]\d{1,2}")
_WRAPPED = re.compile(r"^(?:on\s|[在於于]?\d{4}[-/年]|\d{1,2}[./]\d{1,2}[./])", re.I)
_QUOTE = re.compile(r"^>(?![=]?\s*\d+(?:[.,]\d+)?\s*(?:%|pcs\b|units\b|шт\b|$))")
_CONTACT = re.compile(r"@|(?:https?://|www\.)|(?:tel|phone|mobile|тел|моб)\.?\s*[:+]|^\+?\d[\d ()-]{6}", re.I)


def _mail_header(lines, start):
    """Require a group of mail fields, not just a business label such as 'From:'."""
    first = header_fields(lines[start])
    if not first or 'from' not in first:
        return None
    fields = set(first)
    last = start
    for i in range(start + 1, min(len(lines), start + 14)):
        if not lines[i]:
            continue
        field = header_fields(lines[i])
        if not field or 'from' in field:
            break
        fields.update(field)
        last = i
    if 'date' in fields and ('subject' in fields or (
        'to' in fields and any('@' in v for v in lines[start:last+1])
    )):
        return last
    return None


def _without_history(source):
    raw = source.splitlines()
    lines = [line.strip() for line in raw]
    result = []
    i = 0
    quoted = False
    while i < len(lines):
        line = lines[i]
        if line.startswith('>') and (quoted or _QUOTE.match(line)
                                     or i+1 < len(lines) and _QUOTE.match(lines[i+1])):
            if not quoted:
                _trim_signature(result)
            quoted = True
            i += 1
            continue
        quoted = False
        if not line:
            if result and result[-1]:
                result.append('')
            i += 1
            continue
        divider = ORIGINAL_DIVIDER.fullmatch(line)
        last = i if divider else None
        if not divider and (':' in line or '：' in line):
            last = _mail_header(lines, i)
        author = line
        if last is None and len(line) < 512:
            if (_WRAPPED.match(line) and not line.endswith((':', '：')) and i+1 < len(lines)
                    and len(lines[i+1]) < 512 and not _WRAPPED.match(lines[i+1])
                    and not _ATTRIBUTION.fullmatch(lines[i+1]) and _ATTRIBUTION.fullmatch(line + ' ' + lines[i+1])):
                author += ' ' + lines[i+1]
                i += 1
            if _ATTRIBUTION.fullmatch(author):
                last = i
        if last is not None:
            following = last + 1
            while following < len(lines) and not lines[following]:
                following += 1
            if following < len(lines) and lines[following].startswith('>'):
                # A delimited quote may be followed by another answer from this sender.
                _trim_signature(result)
                quoted = True
                i = following
                continue
            if divider or last != i or _DATED.search(author) or author.lower().startswith('on '):
                break
        result.append(raw[i].rstrip())
        i += 1

    _trim_signature(result)
    return '\n'.join(result).strip()


def _trim_signature(result):
    # A sign-off followed by a short contact block is a signature. Avoid removing
    # a postscript, a table or a long paragraph after a casual closing.
    for index in range(max(0, len(result)-14), len(result)):
        line = result[index].strip()
        if line != '--' and not _SIGNOFF.fullmatch(line):
            continue
        tail = [v.strip() for v in result[index+1:] if v.strip()]
        if any(len(v) > 140 or '\t' in v or re.match(r'^p\.?s\.?\b',v,re.I) for v in tail):
            continue
        if line == '--' or not tail or any(_CONTACT.search(v) for v in tail) or (
            len(tail) <= 2 and all(len(v.split()) <= 4 and not re.search(r'[?!.。！？\d]', v) for v in tail)
        ):
            del result[index:]
            break


def translation_body(plain, markup):
    # The reader prefers HTML. Keep its explicit quote boundaries even for
    # multipart messages whose plain fallback flattens the entire conversation.
    if markup and markup.strip():
        visible = translation_html_text(markup)
        if visible.strip():
            return _without_history(visible)
    return _without_history(plain or '')
