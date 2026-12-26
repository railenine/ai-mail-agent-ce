"""Private work profile supplied by the mailbox owner, independent of email content."""
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Annotated
import unicodedata

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from src.config import settings
from src.mail.message_marks import owner_key

logger = logging.getLogger(__name__)
MAX_BYTES = 16_384


def single_line(value: str) -> str:
    if any(unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} for char in value):
        raise ValueError("Expected a single line of text")
    return value


Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160), AfterValidator(single_line)]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=220), AfterValidator(single_line)]


class OwnerWorkProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Label | None = None
    role: Label | None = None
    duties: list[Detail] = Field(default_factory=list, max_length=12)
    preferences: list[Detail] = Field(default_factory=list, max_length=12)


def _profile_path() -> Path:
    return Path(settings.mail_storage_path) / f".hermes-owner-{owner_key()}.json"


def _decode(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise ValueError("Oversized profile")
    profile = OwnerWorkProfile.model_validate_json(raw)
    return profile.model_dump(exclude_defaults=True)


def read_owner_work_profile(*, strict=False) -> dict:
    """Return only owner-supplied fields, without exposing profile data to logs."""
    try:
        return _decode(read_private(_profile_path()))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        if strict:
            raise
        logger.warning("Private owner work profile unavailable or invalid")
        return {}


def read_private(path: Path, *, max_bytes: int = MAX_BYTES) -> bytes:
    if path.is_symlink():
        raise ValueError("Unsafe settings file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and
                (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077)):
            raise ValueError("Unsafe profile file")
        return stream.read(max_bytes + 1)


def save_owner_work_profile(raw: bytes) -> None:
    """Replace the entire profile; an empty object clears all confirmed details."""
    profile = _decode(raw)
    serialized = json.dumps(profile, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    write_private(_profile_path(), serialized)


def write_private(path: Path, serialized: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(temp_name)
    try:
        # mkstemp creates the file with owner-only permissions.
        with os.fdopen(fd, "wb") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        save_owner_work_profile(sys.stdin.buffer.read(MAX_BYTES + 1))
    except (OSError, ValueError):
        raise SystemExit("Could not save work profile. Check JSON fields, size and private volume permissions.") from None
    print("Work profile saved.")
