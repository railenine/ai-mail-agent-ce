"""Validation and response parsing for a native, single-message IMAP MOVE."""

import re
from dataclasses import dataclass

from src.mail.folders import MailboxFolder, is_move_target, iter_folders, move_source_state

_MAX_UINT32 = 2**32 - 1
_NZ_NUMBER = rb"[1-9][0-9]{0,9}"
_UID_ELEMENT = _NZ_NUMBER + rb"(?::" + _NZ_NUMBER + rb")?"


class IMAPMoveError(Exception):
    """MOVE was not attempted, or its effect could not be confirmed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class IMAPMoveResult:
    """Destination identity obtained from the server's COPYUID response."""

    destination_uidvalidity: int
    destination_uid: int


def valid_uid(value: int) -> bool:
    return type(value) is int and 0 < value <= _MAX_UINT32


def authenticated_capabilities(lines: list[bytes]) -> set[str]:
    # The protocol keeps one payload without the CAPABILITY prefix, followed
    # by the tagged completion text. Do not infer capabilities from that text.
    if len(lines) != 2:
        raise IMAPMoveError("imap_unavailable")
    tokens = lines[0].split(b" ")
    if any(not token or any(byte <= 32 or byte >= 127 or byte in b'(){%*"]\\' for byte in token) for token in tokens):
        raise IMAPMoveError("imap_unavailable")
    capabilities = {token.decode("ascii").upper() for token in tokens}
    if not capabilities & {"IMAP4REV1", "IMAP4REV2"}:
        raise IMAPMoveError("imap_unavailable")
    return capabilities


def mailbox_wire_key(folder: MailboxFolder) -> bytes:
    wire = folder.wire_name or folder.path.encode("utf-8")
    return b"INBOX" if wire.upper() == b"INBOX" else wire


def move_folder_listing(lines: list[bytes]) -> list[MailboxFolder]:
    try:
        return list(iter_folders(lines, strict=True))
    except ValueError as exc:
        raise IMAPMoveError("imap_unavailable") from exc


def listed_mailbox(folders: list[MailboxFolder], path: str) -> MailboxFolder:
    matches = [folder for folder in folders if folder.path == path]
    if len(matches) != 1 or not matches[0].selectable:
        raise IMAPMoveError("folder_unavailable")
    candidate = matches[0]
    key = mailbox_wire_key(candidate)
    if sum(mailbox_wire_key(folder) == key for folder in folders) != 1:
        raise IMAPMoveError("folder_unavailable")
    try:
        candidate.quoted_name()
    except ValueError as exc:
        raise IMAPMoveError("folder_unavailable") from exc
    return candidate


def listed_target(folders: list[MailboxFolder], path: str) -> MailboxFolder:
    target = listed_mailbox(folders, path)
    if not is_move_target(target):
        raise IMAPMoveError("protected_destination")
    return target


def listed_trash(folders: list[MailboxFolder]) -> MailboxFolder:
    candidates = [f for f in folders if f.selectable and rb"\trash" in {flag.lower() for flag in f.flags}]
    if not candidates:
        candidates = [f for f in folders if f.selectable and f.kind == "trash"]
    if len(candidates) != 1:
        raise IMAPMoveError("trash_unavailable")
    return listed_mailbox(folders, candidates[0].path)


def listed_move_folders(
    lines: list[bytes], source_path: str, destination_path: str, *, include_sent: bool = False,
) -> tuple[MailboxFolder, MailboxFolder]:
    folders = move_folder_listing(lines)
    source_folder = listed_mailbox(folders, source_path)
    target_folder = listed_target(folders, destination_path)
    if mailbox_wire_key(source_folder) == mailbox_wire_key(target_folder):
        raise IMAPMoveError("same_folder")
    state = move_source_state(source_folder)
    if state == "protected" or (state == "sent_opt_in" and include_sent is not True):
        raise IMAPMoveError("protected_source")
    return source_folder, target_folder


def _response_codes(lines: list[bytes], name: bytes, *, include_no: bool = False) -> list[bytes]:
    if not lines:
        return []
    # aioimaplib strips the tagged status from the last line and the "* "
    # prefix from earlier untagged lines, but keeps their status prefix.
    status_lines = [lines[-1]]
    status = rb"(?:OK|NO)" if include_no else rb"OK"
    for line in lines[:-1]:
        if match := re.match(rb"(?:\* )?" + status + rb" +(.*)", line, re.I):
            status_lines.append(match[1])
    return [line for line in status_lines if re.match(rb"\[" + name + rb"(?: |])", line, re.I)]


def selection_uidvalidity(lines: list[bytes], *, error: str) -> int:
    values = _response_codes(lines, b"UIDVALIDITY")
    match = re.match(rb"\[UIDVALIDITY (" + _NZ_NUMBER + rb")\](?: |$)", values[0], re.I) if len(values) == 1 else None
    if not match or not valid_uid(int(match[1])) or _response_codes(lines, b"UIDNOTSTICKY", include_no=True):
        raise IMAPMoveError(error)
    return int(match[1])


def check_move_selection(lines: list[bytes], expected_uidvalidity: int) -> None:
    # Existing SELECT OK is writable unless it explicitly reports READ-ONLY.
    # The server SHOULD, rather than MUST, include READ-WRITE when writable.
    if _response_codes(lines, b"READ-ONLY", include_no=True):
        raise IMAPMoveError("source_not_read_write")
    if selection_uidvalidity(lines, error="stale_source") != expected_uidvalidity:
        raise IMAPMoveError("stale_source")


def examine_identity(lines: list[bytes], *, error: str) -> tuple[int, int]:
    """Use only structured EXAMINE data, never the tagged response prose."""
    validity = selection_uidvalidity(lines, error=error)
    counts = [
        match[1] for line in lines[:-1]
        if (match := re.fullmatch(rb"(?:\* )?(0|" + _NZ_NUMBER + rb") EXISTS", line, re.I))
    ]
    if len(counts) != 1 or int(counts[0]) > _MAX_UINT32:
        raise IMAPMoveError(error)
    return validity, int(counts[0])


def search_uids(lines: list[bytes], *, limit: int, error: str) -> set[int]:
    """Decode exactly one untagged SEARCH response in aioimaplib format."""
    if len(lines) != 2:
        raise IMAPMoveError(error)
    tokens = lines[0].split(maxsplit=limit)
    if len(tokens) > limit:
        raise IMAPMoveError(error)
    result = set()
    for token in tokens:
        if not re.fullmatch(_NZ_NUMBER, token):
            raise IMAPMoveError(error)
        uid = int(token)
        if not valid_uid(uid) or uid in result:
            raise IMAPMoveError(error)
        result.add(uid)
    return result


def _singleton_uid(value: bytes) -> int | None:
    first, _, last = value.partition(b":")
    if not last or first == last:
        uid = int(first)
        if valid_uid(uid):
            return uid
    return None


def confirmed_move(lines: list[bytes], expected_uid: int) -> IMAPMoveResult:
    values = _response_codes(lines, b"COPYUID")
    match = re.match(
        rb"\[COPYUID (" + _NZ_NUMBER + rb") (" + _UID_ELEMENT + rb") (" + _UID_ELEMENT + rb")\](?: |$)",
        values[0], re.I,
    ) if len(values) == 1 else None
    if match:
        validity = int(match[1])
        source_uid, destination_uid = _singleton_uid(match[2]), _singleton_uid(match[3])
        if source_uid == expected_uid and valid_uid(validity) and destination_uid is not None:
            return IMAPMoveResult(validity, destination_uid)
    raise IMAPMoveError("move_uncertain")
