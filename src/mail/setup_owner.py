"""Private bootstrap record for browser installations. The .env path is never served or rewritten."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile

from src.config import Settings, settings
from src.mail.owner_work_profile import read_private, write_private


def password_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=3,
                            maxmem=64 * 1024**2, dklen=32)
    return salt + "$" + digest.hex()


def matches(password: str, encoded: str) -> bool:
    if len(password) > 1024 or not password.isascii() or "$" not in encoded:
        return False
    return hmac.compare_digest(encoded, password_hash(password, encoded.partition("$")[0]))


def _path() -> Path:
    return Path(settings.mail_storage_path) / ".community-owner.json"


def _binding() -> str:
    return hashlib.sha256(settings.app_setup_key.get_secret_value().encode()).hexdigest()


def consume_code(issued: int) -> bool:
    """Run under the setup lock. Only persist a timestamp, never a code or a session."""
    path = _path().with_name(".community-setup-used")
    try:
        previous = int(read_private(path, max_bytes=32))
    except FileNotFoundError:
        previous = 0
    if issued <= previous:
        return False
    write_private(path, str(issued).encode("ascii"))
    return True


def read_owner() -> dict | None:
    try:
        data = json.loads(read_private(_path(), max_bytes=2**21))
    except FileNotFoundError:
        return None
    if data["version"] != 1 or data["installation"] != _binding():
        raise ValueError("This archive belongs to another installation")
    return data


def apply_owner(record: dict) -> None:
    """Only these fields may be supplied by the wizard, never database, network or filesystem policy."""
    config = record["config"]
    allowed = {
        "app_auth_username", "app_auth_password", "app_totp_secret", "app_totp_required",
        "imap_enabled", "imap_host", "imap_port", "imap_user", "imap_password", "imap_move_enabled",
        "smtp_host", "smtp_user", "smtp_password", "smtp_from_address", "smtp_port", "smtp_auth_method",
        "mail_sync_on_start", "hermes_api_key", "hermes_api_url", "hermes_background_learning_enabled",
    }
    if set(config) - allowed or "$" not in config["app_auth_password"]:
        raise ValueError("Unexpected owner configuration")
    merged = Settings.model_validate({**settings.model_dump(), **config})
    for key in config:
        setattr(settings, key, getattr(merged, key))


def store_owner(record: dict, first: bool) -> None:
    path = _path()
    raw = json.dumps(dict(record, installation=_binding(), version=1), ensure_ascii=False).encode()
    if len(raw) > 2**21:
        raise ValueError("Too many folders")
    if not first:
        write_private(path, raw)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Publish a complete file exclusively. A second first-run request cannot replace an owner.
    fd, pending = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            os.rename(pending, path)  # On Windows rename refuses an existing destination.
        else:
            os.link(pending, path)
    finally:
        Path(pending).unlink(missing_ok=True)
