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


def _path(root):
    return Path(root) / f".sync-{owner_key()}.json"


def read_sync(root):
    try:
        return SyncPreferences.model_validate_json(read_private(_path(root)))
    except FileNotFoundError:
        return SyncPreferences()


def save_sync(root, value: SyncPreferences):
    write_private(_path(root), value.model_dump_json().encode())
