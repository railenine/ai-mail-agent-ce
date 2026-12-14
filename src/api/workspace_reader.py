"""Short-lived selectors for cards observed by the authenticated live reader."""

import base64
import hmac
import json
import time
from dataclasses import dataclass, replace

from src.mail.folders import MailboxFolder
from src.mail.imap_move import valid_uid
from src.mail.live_pdf import _BINDING, _FOLDER, _encode, _signing_key

_PURPOSE = "workspace-live-reader-body-v1"
_TTL = 30 * 60


@dataclass(frozen=True, slots=True)
class LiveCard:
    folder: MailboxFolder
    uid_validity: int
    uid: int
    move_allowed: bool

    @property
    def location(self):
        return {"folder": self.folder.path, "uid_validity": self.uid_validity, "uid": self.uid}

    def present(self, message: dict) -> dict:
        location = self.location
        return {
            **message, "folder": self.folder.path, "observed_location": location,
            "mailbox_locations": [location],
        }


def reader_key() -> bytes:
    # Distinct from attachment and MOVE scopes, and bound to the IMAP account.
    return _signing_key(_PURPOSE)


def read_flag_key() -> bytes:
    return _signing_key("workspace-explicit-read-v1")


def issue_read_selector(card: LiveCard) -> str | None:
    return issue_body_selector(replace(card, move_allowed=False), read_flag_key())


def reader_account_context() -> str:
    # Separate from selector signing keys and all folder and MOVE metadata.
    return _signing_key("workspace-reader-account-context-v1").hex()


def body_context(card: LiveCard, key: bytes) -> str:
    # IMAP fixes the original message bytes for a UID within its folder epoch.
    # This is a content identity for quiet refreshes, never a readable selector.
    wire = card.folder.wire_name or card.folder.path.encode("utf-8")
    identity = json.dumps(
        [card.folder.path, _encode(wire), card.uid_validity, card.uid],
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.digest(key, b"context\0" + identity, "sha256").hex()


def issue_body_selector(card: LiveCard, key: bytes) -> str | None:
    # Retain the exact server-listed wire spelling (e.g. modified UTF-7).
    path = card.folder.path
    try:
        wire = (card.folder.wire_name or path.encode("utf-8")).decode("utf-8")
    except UnicodeError:
        return None
    if not _FOLDER.fullmatch(path) or not _FOLDER.fullmatch(wire):
        return None
    data = json.dumps(
        [int(time.time()), path, wire, card.uid_validity, card.uid, card.move_allowed],
        separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    binding = _encode(data + hmac.digest(key, data, "sha256"))
    return binding if _BINDING.fullmatch(binding) else None


def read_body_selector(binding: str | None, key: bytes) -> LiveCard | None:
    if binding is None or not _BINDING.fullmatch(binding):
        return None
    try:
        value = binding.encode("ascii")
        signed = base64.urlsafe_b64decode(value + b"=" * (-len(value) % 4))
        if len(signed) <= 32 or _encode(signed) != binding:
            return None
        data, mac = signed[:-32], signed[-32:]
        if not hmac.compare_digest(mac, hmac.digest(key, data, "sha256")):
            return None
        issued, path, wire, epoch, uid, move_allowed = json.loads(data)
        if not (
            type(issued) is int and 0 <= int(time.time()) - issued < _TTL
            and isinstance(path, str) and _FOLDER.fullmatch(path)
            and isinstance(wire, str) and _FOLDER.fullmatch(wire)
            and valid_uid(epoch) and valid_uid(uid) and type(move_allowed) is bool
        ):
            return None
        return LiveCard(MailboxFolder(path, None, True, wire_name=wire.encode("utf-8")), epoch, uid, move_allowed)
    except (ValueError, TypeError, RecursionError):
        return None
