"""Extract stored values only, inside the disposable attachment reader process."""

import csv
import re
import zipfile
from io import BytesIO, StringIO
from xml.etree import ElementTree as ET

EXTENSIONS = frozenset({".txt", ".csv", ".tsv", ".pdf", ".docx", ".odt", ".xlsx", ".ods"})
MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 12_000
MAX_ROWS = 2_000
MAX_COLUMNS = 128
MAX_SHEETS = 16
MAX_PAGES = 40
MAX_XML = 6 * 1024 * 1024


class _Unavailable(ValueError):
    """Only these fixed messages may leave the parser."""


class _Text:
    def __init__(self):
        self.output = StringIO()
        self.partial = False
        self.truncated = False
        self.locations = []

    @property
    def full(self):
        return self.truncated or self.output.tell() >= MAX_TEXT

    def line(self, text, label="", **location):
        text = text.rstrip()
        if not text:
            return
        prefix = ("\n" if self.output.tell() else "") + label
        remaining = MAX_TEXT - self.output.tell()
        if len(prefix) + len(text) > remaining:
            self.partial = True
            self.truncated = True
        if remaining > len(prefix):
            self.output.write(prefix)
            if location:
                self.locations.append((self.output.tell(), location))
            self.output.write(text[:remaining - len(prefix)])


def _plain(data, extension, out):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1251")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
        raise _Unavailable("Файл не похож на текстовый документ.")
    if extension == ".txt":
        out.line(text)
        return
    # Bound even the first record: a long run of separators must not allocate
    # millions of empty cells before the column cap can take effect.
    sample = text[:MAX_TEXT * 8]
    out.partial = len(sample) < len(text)
    header = sample.partition("\n")[0]
    separator = "\t" if extension == ".tsv" else max((",", ";", "\t"), key=header.count)
    rows = csv.reader(StringIO(sample, newline=""), delimiter=separator)
    for index, row in enumerate(rows):
        if index >= MAX_ROWS or out.full:
            out.partial = True
            break
        if len(row) > MAX_COLUMNS:
            out.partial = True
        out.line("\t".join(row[:MAX_COLUMNS]), record=index + 1)


class _Tree(ET.TreeBuilder):
    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, *args):
        # Reject declarations at the XML parser level, including UTF-16 input.
        raise _Unavailable("Документ содержит недопустимые объявления XML.")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 64 or self.nodes > 100_000 or len(attrs) > 256:
            raise _Unavailable("Слишком сложная структура документа.")
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


def _xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > MAX_XML:
        raise _Unavailable("Слишком большой раздел документа.")
    with archive.open(info) as part:
        data = part.read(MAX_XML + 1)
    if len(data) != info.file_size:
        raise _Unavailable("Не удалось прочитать раздел документа.")
    return ET.fromstring(data, parser=ET.XMLParser(target=_Tree()))


def _tag(name):
    return name.rsplit("}", 1)[-1]


def _attribute(node, name, default=""):
    return next((value for key, value in node.attrib.items() if _tag(key) == name), default)


def _rich_text(node):
    # Ignore phonetic guides and markup. Shared strings may have rich text runs.
    return "".join(part.text or "" for part in node.findall("./{*}t") + node.findall("./{*}r/{*}t"))


def _sheets(archive, out):
    files = set(archive.namelist())
    if "xl/workbook.xml" not in files:
        # Simple exports may have numbered sheets but no workbook metadata.
        found = [int(match[1]) for name in files
                 if (match := re.fullmatch(r"xl/worksheets/sheet([1-9][0-9]{0,5})\.xml", name))]
        for number in sorted(found):
            yield f"xl/worksheets/sheet{number}.xml", f"Лист {number}"
        return
    workbook = _xml(archive, "xl/workbook.xml")
    links = _xml(archive, "xl/_rels/workbook.xml.rels")
    paths = {}
    for link in links:
        target = link.get("Target", "")
        if link.get("TargetMode", "Internal") != "Internal":
            continue
        if re.fullmatch(r"(?:/xl/)?worksheets/[^/\\]+\.xml", target):
            paths[link.get("Id")] = "xl/" + target.removeprefix("/xl/")
    seen = set()
    for number, sheet in enumerate(workbook.iterfind("./{*}sheets/{*}sheet"), 1):
        path = paths.get(_attribute(sheet, "id"))
        if sheet.get("state", "visible") != "visible" or path not in files or path in seen:
            out.partial = True
            continue
        seen.add(path)
        name = sheet.get("name", "").strip()
        yield path, f"Лист {number}" + (" · " + name[:128] if name else "")


def _xlsx(archive, out):
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        shared = [_rich_text(node) for node in _xml(archive, "xl/sharedStrings.xml").findall("./{*}si")]
    for number, (path, title) in enumerate(_sheets(archive, out), 1):
        if number > MAX_SHEETS or out.full:
            out.partial = True
            break
        sheet = _xml(archive, path)
        label = title + "\n"
        hidden = set()
        for columns in sheet.iterfind("./{*}cols/{*}col"):
            if columns.get("hidden") in ("1", "true"):
                first, last = int(columns.get("min")), int(columns.get("max"))
                hidden.update(range(max(first - 1, 0), min(last, MAX_COLUMNS)))
        for index, row in enumerate(sheet.iterfind("./{*}sheetData/{*}row")):
            if index >= MAX_ROWS or out.full:
                out.partial = True
                break
            if row.get("hidden") in ("1", "true"):
                out.partial = True
                continue
            cells = []
            for cell in row.iterfind("./{*}c"):
                column = len(cells)
                if "r" in cell.attrib:
                    coord = re.fullmatch(r"([A-Z]{1,3})[0-9]{1,7}", cell.get("r"))
                    if not coord:
                        raise _Unavailable("Не удалось определить адрес ячейки.")
                    column = 0
                    for letter in coord[1]:
                        column = column * 26 + ord(letter) - 64
                    column -= 1
                if not len(cells) <= column < MAX_COLUMNS:
                    out.partial = True
                    continue
                cells.extend([""] * (column - len(cells)))
                if column in hidden:
                    out.partial = True
                    cells.append("")
                    continue
                kind = cell.get("t")
                value = cell.findtext("./{*}v", "")
                if kind == "s":
                    if not re.fullmatch(r"[0-9]{1,6}", value) or int(value) >= len(shared):
                        raise _Unavailable("Не удалось прочитать строку таблицы.")
                    value = shared[int(value)]
                elif kind == "inlineStr":
                    inline = cell.find("./{*}is")
                    value = _rich_text(inline) if inline is not None else ""
                elif not value and cell.find("./{*}f") is not None:
                    out.partial = True
                cells.append(value[:MAX_TEXT])
                out.partial |= len(value) > MAX_TEXT
            text = "\t".join(cells)
            if text.strip():
                address = row.get("r", "")
                location = {"sheet": number}
                if re.fullmatch(r"[1-9][0-9]{0,6}", address):
                    location["row"] = int(address)
                out.line(text, label, **location)
                label = ""


def _paragraph(node):
    if _tag(node.tag) == "r" and node.find("./{*}rPr/{*}vanish") is not None:
        return ""
    parts = [node.text or ""]
    for child in node:
        tag = _tag(child.tag)
        if tag in ("line-break", "br", "cr"):
            parts.append("\n")
        elif tag == "tab":
            parts.append("\t")
        elif tag == "s":
            parts.append(" ")
        elif tag not in ("annotation", "tracked-changes", "del", "instrText", "drawing"):
            parts.append(_paragraph(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _paragraphs(root):
    for child in root:
        tag = _tag(child.tag)
        if tag in ("p", "h"):
            yield _paragraph(child)
        elif tag not in ("annotation", "tracked-changes", "del", "drawing"):
            yield from _paragraphs(child)


def _repeat(node, key, limit, out):
    count = _attribute(node, key, "1")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", count):
        raise _Unavailable("Некорректное повторение ячеек.")
    out.partial |= int(count) > limit
    return min(limit, int(count))


def _ods(root, out):
    tables = root.iterfind("./{*}body/{*}spreadsheet/{*}table")
    for number, sheet in enumerate(tables, 1):
        if number > MAX_SHEETS or out.full:
            out.partial = True
            break
        if _attribute(sheet, "display", "true") in ("false", "0"):
            out.partial = True
            continue
        name = _attribute(sheet, "name").strip()
        label = f"Лист {number}" + (" · " + name[:128] if name else "") + "\n"
        remaining = MAX_ROWS
        for row in sheet.iterfind(".//{*}table-row"):
            if not remaining or out.full:
                out.partial = True
                break
            if _attribute(row, "visibility", "visible") != "visible":
                out.partial = True
                remaining -= _repeat(row, "number-rows-repeated", remaining, out)
                continue
            cells = []
            for cell in row:
                if _tag(cell.tag) not in ("table-cell", "covered-table-cell"):
                    continue
                if len(cells) >= MAX_COLUMNS:
                    out.partial = True
                    break
                value = " ".join(_paragraphs(cell))
                if not value:
                    for name in ("string-value", "value", "date-value", "time-value", "boolean-value"):
                        value = _attribute(cell, name)
                        if value:
                            break
                if not value and _attribute(cell, "formula"):
                    out.partial = True
                count = _repeat(cell, "number-columns-repeated", MAX_COLUMNS - len(cells), out)
                out.partial |= len(value) > MAX_TEXT
                cells.extend([value[:MAX_TEXT]] * count)
            count = _repeat(row, "number-rows-repeated", remaining, out)
            remaining -= count
            text = "\t".join(cells)
            if text.strip():
                for offset in range(count):
                    if out.full:
                        out.partial = True
                        break
                    out.line(text, label, sheet=number, row=MAX_ROWS - remaining - count + offset + 1)
                    label = ""


def _office(data, extension, out):
    with zipfile.ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        if (len(files) > 1024 or len(set(archive.namelist())) != len(files)
                or sum(item.file_size for item in files) > 32 * 1024 * 1024):
            raise _Unavailable("Слишком большой или неоднозначный архив документа.")
        for item in files:
            if (item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or item.flag_bits & 1 or item.orig_filename != item.filename
                    or item.filename.startswith("/") or "\\" in item.filename or ".." in item.filename.split("/")):
                raise _Unavailable("Неподдерживаемая структура архива документа.")
        if extension == ".xlsx":
            return _xlsx(archive, out)
        root = _xml(archive, "word/document.xml" if extension == ".docx" else "content.xml")
        if extension == ".ods":
            return _ods(root, out)
        body = root.find("./{*}body" if extension == ".docx" else "./{*}body/{*}text")
        if body is not None:
            for paragraph in _paragraphs(body):
                if out.full:
                    out.partial = True
                    break
                out.line(paragraph)


def _pdf(data, out):
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise _Unavailable("PDF защищён паролем.")
    for number, page in enumerate(reader.pages, 1):
        if number > MAX_PAGES or out.full:
            out.partial = True
            break
        text = page.extract_text().strip()
        if text:
            out.line(text, f"Страница {number}\n", page=number)
        else:
            out.partial = True
    if not out.output.tell():
        raise _Unavailable("В PDF не найден текстовый слой. Распознавание сканов недоступно.")


def extract(filename: str, data: bytes, *, locations=None) -> tuple[str, bool]:
    """Return bounded text and whether any content was omitted. Never expose parser diagnostics."""
    extension = "." + filename.rpartition(".")[2].lower() if "." in filename else ""
    if extension not in EXTENSIONS:
        raise _Unavailable("Формат документа не поддерживается.")
    if len(data) > MAX_BYTES:
        raise _Unavailable("Размер файла превышает 8 МиБ.")
    out = _Text()
    try:
        if extension == ".pdf":
            _pdf(data, out)
        elif extension in (".txt", ".csv", ".tsv"):
            _plain(data, extension, out)
        else:
            _office(data, extension, out)
        raw = out.output.getvalue()
        text = raw.strip()
        if not text:
            raise _Unavailable("В документе нет доступного текста.")
        text.encode("utf-8")
        if locations is not None:
            trim = len(raw) - len(raw.lstrip())
            locations.extend({"start": max(0, pos - trim), **meta} for pos, meta in out.locations)
        return text, out.partial
    except _Unavailable:
        raise
    except Exception:
        raise _Unavailable("Не удалось прочитать документ. Проверьте формат и защиту файла.") from None
