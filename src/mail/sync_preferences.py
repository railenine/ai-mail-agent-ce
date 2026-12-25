"""Mailbox-local archive preferences. Never remove originals to meet the reserve."""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import read_private, write_private


class SyncPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    interval_seconds: Literal[30, 60, 120, 300] = 30
    reserve_gb: Literal[2, 5, 10] = 2
    incremental_imap: bool = True


def _path(root):
    return Path(root) / f".sync-{owner_key()}.json"


def _disabled(root):
    # Older releases strictly reject unknown JSON fields, even when checking
    # free space. Keep the opt-out separate so rollback can always import mail.
    return Path(root) / f".imap-deltas-off-{owner_key()}"


def read_sync(root):
    try:
        value = SyncPreferences.model_validate_json(read_private(_path(root)))
    except FileNotFoundError:
        value = SyncPreferences()
    if _disabled(root).exists():
        value.incremental_imap = False
    return value


def _set_enabled(root, enabled):
    if enabled:
        _disabled(root).unlink(missing_ok=True)
    else:
        write_private(_disabled(root), b"disabled")


def save_sync(root, value: SyncPreferences):
    previous = read_sync(root)
    toggle = value.incremental_imap != previous.incremental_imap
    if toggle:
        _set_enabled(root, value.incremental_imap)
    if (value.interval_seconds, value.reserve_gb) == (previous.interval_seconds, previous.reserve_gb):
        return
    try:
        write_private(_path(root), value.model_dump_json(exclude={"incremental_imap"}).encode())
    except OSError:
        if toggle:
            _set_enabled(root, previous.incremental_imap)
        raise
