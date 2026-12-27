"""Resolve model references against the exact, bounded material sent to Hermes."""
import re

INSTRUCTIONS = (
    " Для факта из письма укажи [#id], из текста файла — [#id:part_id:строка], где строка "
    "считается от 1 в показанном тексте файла, включая заголовки. Не придумывай координаты. "
    "Предложение, заказ, отгрузка и подтверждённая приёмка — разные события."
)
_MARK = re.compile(r"\[#(\d+)(?::(\d+):(\d+))?\]")


def _fragment(doc, line):
    rows = doc["text"].split("\n")
    if not 1 <= line <= len(rows) or not rows[line - 1].strip():
        return None
    start = sum(len(row) + 1 for row in rows[:line - 1])
    location = {"line": line}
    for pos in reversed(doc.get("locations", [])):
        if pos["start"] <= start:
            if pos["start"] == start or ("page" in pos and not rows[line - 1].startswith("Страница ")):
                location.update({k: v for k, v in pos.items() if k != "start"})
            break
    return {"location": location, "quote": rows[line - 1][:360]}


def _excerpt(doc, text):
    # A fallback excerpt helps navigate unreferenced files. It is never a citation.
    words = set(re.findall(r"[\w-]{3,}", text.casefold()))
    rows = doc["text"].split("\n")

    def score(i):
        return len(words.intersection(re.findall(r"[\w-]{3,}", rows[i].casefold())))

    best = max((i for i, row in enumerate(rows) if row.strip()), key=score, default=None)
    return _fragment(doc, best + 1) if best is not None else {"location": None, "quote": ""}


def resolve(text, docs, valid_ids, warnings):
    """Keep [#id] compatible. Offsets refer to Unicode code points in the returned text."""
    valid = {str(uid) for uid in valid_ids}
    files = {(str(doc["id"]), str(doc["part_id"])): doc for doc in docs}
    citations, first = [], {}
    shift = 0

    def replace(match):
        nonlocal shift
        uid, part, line = match.groups()
        marker = None
        if uid in valid and part is None:
            return match[0]
        doc = files.get((uid, part))
        if doc and len(line) <= 5 and len(citations) < 64:
            fragment = _fragment(doc, int(line))
            if fragment:
                citations.append(dict(id=doc["id"], part_id=doc["part_id"],
                                      offset=match.start() + shift, **fragment))
                first.setdefault((uid, part), fragment)
                marker = f"[#{uid}]"
        if marker is None:
            marker = "[источник не подтверждён]"
            warnings.add("Ссылка вне подборки или без подтверждённых координат исключена.")
        shift += len(marker) - len(match[0])
        return marker

    text = _MARK.sub(replace, text)
    sources = []
    for key, doc in files.items():
        metadata = {k: doc[k] for k in ("id", "part_id", "source_ref", "filename", "partial")}
        metadata["original_sha256"] = doc.get("original_sha256")
        sources.append(dict(**metadata, cited=key in first, **(first.get(key) or _excerpt(doc, text))))
    return text, sources, citations
