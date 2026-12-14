"""Compact redundant vertical spacing in the reader's already-sanitized HTML."""

import html
import re


_INLINE = {"abbr", "b", "em", "i", "s", "small", "span", "strong", "sub", "sup", "u"}
_INLINE_BOUNDARIES = _INLINE | {"a"}
_PROTECTED = {"pre", "code", "table", "ul", "ol", "dl", "audio", "video"}
_PRESERVE_SPACE = re.compile(r'\bwhite-space:\s*(?:pre(?:-wrap|-line)?|break-spaces)\b', re.I)
_ZERO_MARGIN = re.compile(r'(?:style="|;)\s*margin:\s*0(?:pt|px)?(?:\s+0(?:pt|px)?){0,3}\s*(?=;|")', re.I)


def _blank_text(token):
    return (html.unescape(token) if token.startswith("&") else token).isspace()


def _compact_gap(parts, pending, left, right):
    if "edge" in (left, right) or ("block" in (left, right) and "text" not in (left, right)):
        remaining = 0
    elif left == right == "text":
        remaining = 2
    else:
        # A div or a zero-margin paragraph starts a line, but adds no margin.
        remaining = 1
    for pos in pending:
        token = parts[pos]
        if not remaining:
            parts[pos] = ""
        elif token == "<br><br>":
            parts[pos] = "<br>" * remaining
            remaining = 0
        elif token or left == right == "text":
            parts[pos] = token or "<br>"
            remaining -= 1


def compact_spacing(parts, nodes):
    # Find whole spacer paragraphs, including nested formatting tags. A single
    # backwards scan avoids repeatedly searching the contents of deep wrappers.
    by_start = {node.start: node for node in nodes}
    spacers = {}
    protected = {}
    flat_boundaries = set()
    next_content = next_filler = len(parts)
    for pos in range(len(parts) - 1, -1, -1):
        token = parts[pos]
        node = by_start.get(pos)
        if node:
            if node.tag in _PROTECTED or _PRESERVE_SPACE.search(token):
                protected[pos] = node.stop
            elif node.tag in {"p", "div"}:
                if next_content >= node.stop:
                    spacers[pos] = (node.stop, "<br><br>" if next_filler < node.stop else "")
                elif node.tag == "div" or _ZERO_MARGIN.search(token):
                    flat_boundaries.update((pos, node.stop - 1))
                continue
            elif node.tag in _INLINE:
                continue
        elif token.startswith(("<br>", "<br ")) or token in {"&nbsp;", "\xa0"}:
            next_filler = pos
            continue
        elif token.startswith("</") or _blank_text(token):
            continue
        next_content = pos

    # Positions stay stable for the quote/signature boundaries computed by the
    # formatter. Only spacer tokens are blanked or replaced with a plain break.
    pending = []
    left = "edge"
    pos = 0
    while pos < len(parts):
        token = parts[pos]
        spacer = spacers.get(pos)
        if spacer or token.startswith(("<br>", "<br ")):
            pending.append(pos)
            if spacer:
                stop, parts[pos] = spacer
                parts[pos + 1:stop] = [""] * (stop - pos - 1)
                pos = stop
            else:
                pos += 1
            continue

        node = by_start.get(pos)
        stop = protected.get(pos)
        if stop:
            boundary = "text" if node.tag in _INLINE_BOUNDARIES or node.tag in {"code", "audio", "video"} else "block"
            following = boundary
        elif (node and node.tag in _INLINE_BOUNDARIES) or (token.startswith("</") and token[2:-1] in _INLINE_BOUNDARIES):
            pos += 1
            continue
        elif _blank_text(token):
            pos += 1
            continue
        elif node:
            boundary, following = "flat" if pos in flat_boundaries else "block", "edge"
        elif token.startswith("</"):
            boundary, following = "edge", "flat" if pos in flat_boundaries else "block"
        else:
            boundary = following = "text"

        if pending:
            _compact_gap(parts, pending, left, boundary)
            pending.clear()
        left = following
        pos = stop or pos + 1
    for idx in pending:
        parts[idx] = ""
