"""Parse mailbox metadata returned by an IMAP LIST command."""

import base64
import binascii
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from unicodedata import normalize


_LIST_ROW = re.compile(
    rb'^(?:LIST +)?\((?P<flags>[^)]*)\) +(?P<delimiter>NIL|"(?:\\.|[^"\\])*") +(?P<name>.+)$',
    re.IGNORECASE,
)
_LITERAL = re.compile(rb"\{(\d+)\}")
_QUOTED = re.compile(rb'"(?:\\.|[^"\\])*"')
_UTF7_RUN = re.compile(r"&([A-Za-z0-9+,]*)-")
_FOLDER_NAMES = {
    "drafts": {"draft", "drafts", "черновики"},
    "sent": {
        "sent", "sent mail", "sent items", "sent messages", "отправленные",
        "отправленные письма", "исходящие", "gesendet", "gesendete elemente",
        "envoyés", "messages envoyés", "éléments envoyés", "enviados",
        "correio enviado", "posta inviata", "verzonden", "wysłane", "送信済み",
        "送信済みメール", "已发送", "已傳送", "보낸 편지함",
    },
    "trash": {"trash", "deleted", "deleted items", "deleted messages", "bin", "корзина", "удалённые", "удаленные"},
}
_JUNK_NAMES = {"junk", "junk mail", "junk e-mail", "spam", "spam mail", "спам", "нежелательная почта"}
_NON_FILING_NAMES = _FOLDER_NAMES["trash"] | _JUNK_NAMES | {
    "all", "all mail", "all messages", "important", "flagged", "starred", "вся почта", "важные", "помеченные",
}
_NON_FILING_FLAGS = {
    rb"\trash", rb"\junk", rb"\spam", rb"\all", rb"\allmail", rb"\flagged", rb"\starred", rb"\important",
}
_PROTECTED_MOVE_NAMES = _NON_FILING_NAMES | _FOLDER_NAMES["drafts"] | {"archive", "archives", "outbox", "snoozed", "архив"}
_PROTECTED_MOVE_FLAGS = _NON_FILING_FLAGS | {rb"\drafts", rb"\archive", rb"\outbox", rb"\snoozed"}


@dataclass(frozen=True)
class MailboxFolder:
    path: str
    delimiter: str | None
    selectable: bool
    wire_name: bytes = field(default=b"", repr=False, compare=False)
    kind: str = field(default="folder", compare=False)
    flags: frozenset[bytes] = field(default_factory=frozenset, repr=False, compare=False)
    folder_conflict: bool = field(default=False, compare=False)

    @property
    def by_cargo(self) -> bool:
        parts = self.path.split(self.delimiter) if self.delimiter else [self.path]
        return any(part.strip().casefold() == "перемещения" for part in parts)

    def quoted_name(self) -> str:
        name = (self.wire_name or self.path.encode("utf-8")).decode("utf-8")
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("Invalid IMAP mailbox name")
        return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(value: bytes) -> bytes:
    return re.sub(rb"\\(.)", rb"\1", value[1:-1])


def _decode_path(value: bytes) -> str:
    if not value.isascii():
        return value.decode("utf-8", errors="replace")

    def decode_run(match: re.Match[str]) -> str:
        encoded = match[1].replace(",", "/")
        if not encoded:
            return "&"
        try:
            decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
            return decoded.decode("utf-16-be")
        except (binascii.Error, UnicodeError):
            return match[0]

    return _UTF7_RUN.sub(decode_run, value.decode("ascii"))


def _folder_leaf(path: str, delimiter: str | None) -> str:
    leaf = path.rsplit(delimiter, 1)[-1] if delimiter else path
    return normalize("NFC", leaf.strip().casefold())


def move_source_state(folder: MailboxFolder) -> str:
    """Classify filing policy from fresh server LIST metadata, not message headers."""
    leaf = _folder_leaf(folder.path, folder.delimiter)
    flags = {flag.lower() for flag in folder.flags}
    if (
        not folder.selectable
        or folder.kind in {"trash", "drafts", "junk", "spam", "archive", "all", "flagged", "important"}
        or flags & _PROTECTED_MOVE_FLAGS
        or leaf in _PROTECTED_MOVE_NAMES
    ):
        return "protected"
    if folder.kind == "sent" or rb"\sent" in flags or leaf in _FOLDER_NAMES["sent"]:
        return "sent_opt_in"
    return "eligible"


def is_move_target(folder: MailboxFolder) -> bool:
    """Allow filing into INBOX and selectable, non-system folders."""
    return move_source_state(folder) == "eligible"


def is_observed_filing_folder(folder: MailboxFolder) -> bool:
    """Track physical moves, including into Sent/Archive, independently of write policy."""
    excluded_kinds = {"trash", "junk", "spam", "all", "flagged", "starred", "important"}
    return (folder.selectable and folder.kind not in excluded_kinds
            and not _NON_FILING_FLAGS.intersection(flag.lower() for flag in folder.flags)
            and _folder_leaf(folder.path, folder.delimiter) not in _NON_FILING_NAMES)


def _folder_kind(path: str, delimiter: str | None, flags: set[bytes]) -> str:
    if path.upper() == "INBOX":
        return "inbox"
    for flag, kind in ((rb"\drafts", "drafts"), (rb"\sent", "sent"), (rb"\trash", "trash")):
        if flag in flags:
            return kind
    leaf = _folder_leaf(path, delimiter)
    return next((kind for kind, aliases in _FOLDER_NAMES.items() if leaf in aliases), "folder")


def iter_folders(lines: Iterable[bytes], *, strict: bool = False) -> Iterator[MailboxFolder]:
    """Parse LIST rows without collapsing duplicate decoded paths."""
    tokens = iter(lines)
    for line in tokens:
        row = _LIST_ROW.fullmatch(line.rstrip(b" \t"))
        if not row:
            if strict:
                raise ValueError("Invalid LIST row")
            continue
        name, delimiter = row["name"], row["delimiter"]
        if literal := _LITERAL.fullmatch(name):
            data = next(tokens, None)
            if data is None or len(literal[1]) > 10 or len(data) != int(literal[1]):
                if strict:
                    raise ValueError("Invalid LIST literal")
                continue
            name = bytes(data)
        elif _QUOTED.fullmatch(name):
            name = _unquote(name)
        elif re.search(rb'[\s"]', name):
            if strict:
                raise ValueError("Invalid LIST name")
            continue

        path = _decode_path(name)
        if not path:
            if strict:
                raise ValueError("Empty LIST name")
            continue
        raw_flags = frozenset(row["flags"].split())
        flags = {flag.lower() for flag in raw_flags}
        separator = None if delimiter.upper() == b"NIL" else _unquote(delimiter).decode("ascii", errors="replace")
        if strict and (separator is not None and (len(separator) != 1 or not separator.isascii())):
            raise ValueError("Invalid LIST delimiter")
        yield MailboxFolder(
            path=path,
            delimiter=separator,
            selectable=not (flags & {rb"\noselect", rb"\nonexistent"}),
            wire_name=name,
            kind=_folder_kind(path, separator, flags),
            flags=raw_flags,
        )


def parse_folders(lines: Iterable[bytes]) -> list[MailboxFolder]:
    folders = {folder.path: folder for folder in iter_folders(lines)}
    return sorted(folders.values(), key=lambda folder: (folder.path.upper() != "INBOX", folder.path.casefold()))
