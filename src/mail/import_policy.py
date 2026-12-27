"""Mailbox owner selection for background downloads. Never expire archived mail."""
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from src.config import settings
from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import read_private, write_private


_MAX_BYTES = 1024 * 1024
FolderPath = Annotated[str, StringConstraints(min_length=1, max_length=1024, pattern=r"^[^\x00-\x1f\x7f]+$")]


class ImportPolicy(BaseModel):
    """Exact LIST paths. An empty selection never falls back to all folders."""

    model_config = ConfigDict(extra="forbid", strict=True)
    folders: list[FolderPath] = Field(max_length=4096)
    drafts: bool
    # Absolute UTC date, fixed at setup. Do not slide the cutoff on every scan.
    since: date | None = None
    keep_archive: Literal[True] = True

    @field_validator("folders")
    @classmethod
    def unique_paths(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Duplicate folder selection")
        return value

    def selected(self, catalog):
        paths = set(self.folders)
        return [f for f in catalog if f.selectable and not f.folder_conflict
                and (self.drafts if f.kind == "drafts" else f.path in paths)]


def _path(root):
    return Path(root) / f".import-{owner_key()}.json"


def read_import_policy(root) -> ImportPolicy | None:
    # Only the absence of the file indicates a legacy all-mail installation.
    # A corrupt selection or a permissions error must stop import.
    try:
        raw = read_private(_path(root), max_bytes=_MAX_BYTES)
    except FileNotFoundError:
        if settings.app_setup_key.get_secret_value():
            return ImportPolicy(folders=[], drafts=False)
        return None
    if len(raw) > _MAX_BYTES:
        raise ValueError("Oversized folder selection")
    return ImportPolicy.model_validate_json(raw)


def save_import_policy(root, policy: ImportPolicy) -> None:
    raw = policy.model_dump_json().encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("Oversized folder selection")
    write_private(_path(root), raw)
