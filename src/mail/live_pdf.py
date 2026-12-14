"""Short-lived read-only references to one PDF in exact live message bytes."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from email.errors import MessageError

from src.mail.archive_attachments import (
    MAX_MIME_LINES,
    MAX_MIME_PARTS,
    ArchiveLimitExceeded,
    _line_breaks,
    _parse_original,
    attachment_parts,
    is_original_sha256,
    payload_is_downloadable,
)

LIVE_PDF_TTL = 5 * 60
LIVE_PDF_BINDING_MAX_LENGTH = 6144
_BINDING = re.compile(rf"[A-Za-z0-9_-]{{1,{LIVE_PDF_BINDING_MAX_LENGTH}}}")
_FOLDER = re.compile(r"[^\x00-\x1f\x7f\ud800-\udfff]{1,1024}")
_FILENAME = re.compile(r"[^\x00-\x1f\x7f]{1,255}")
_PDF_HEADER = re.compile(rb"%PDF-[0-9]\.[0-9][\r\n]")
_MIME_ERRORS = (ArchiveLimitExceeded, RecursionError, ValueError, TypeError, MessageError, LookupError, AttributeError)
_FALLBACK_KEY = secrets.token_bytes(32)


def __getattr__(name: str):
    # Preserve the panel's live_pdf.settings attribute without loading the
    # panel configuration when another service imports the MIME readers.
    if name == "settings":
        from src.config import settings

        return settings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@dataclass(frozen=True)
class LivePDFReference:
    folder: str
    uid_validity: int
    uid: int
    original_sha256: str
    part_id: int


def pdf_payload(item) -> bytes | None:
    """Apply MIME, exact slot, filename, size and magic checks before serving a PDF."""
    part = item.part
    if (
        not item.downloadable or not part.get_filename()
        or not _FILENAME.fullmatch(item.filename)
        or len(part.get_all("Content-Type", [])) != 1
        or part.get_content_type() != "application/pdf"
    ):
        return None
    payload = part.get_payload(decode=True)
    if payload_is_downloadable(part, payload) and _PDF_HEADER.match(payload):
        return payload
    return None


def live_pdf_candidates(message, raw: bytes, displayed: list[tuple]):
    """Capture ordinals for the very same MIME objects used for the live labels."""
    try:
        if not any(part.get_content_type() == "application/pdf" for part, _ in displayed):
            return None
        if _line_breaks(raw) > MAX_MIME_LINES or len({id(part) for part, _ in displayed}) != len(displayed):
            return None
        positions = {id(part): (index, name) for index, (part, name) in enumerate(displayed)}
        candidates = []
        for item in attachment_parts(message):
            position = positions.get(id(item.part))
            if position is not None:
                index, name = position
                if name == item.filename and pdf_payload(item) is not None:
                    candidates.append((index, item.part_id, name))
    except _MIME_ERRORS:
        return None
    if candidates:
        return hashlib.sha256(raw).hexdigest(), sorted(candidates)
    return None


def _signing_key(purpose: str = "workspace-live-pdf-v1") -> bytes:
    from src.mail.live_pdf import settings

    # Use a strong shared deployment secret when available. Never authenticate
    # a capability with the public default; single-worker installs can fall back
    # to an ephemeral process key without adding a deployment requirement.
    secret = settings.secret_key.strip()
    key = secret.encode("utf-8") if len(secret) >= 32 else _FALLBACK_KEY
    account = [purpose, settings.imap_host.casefold(), settings.imap_port, "tls", settings.imap_user]
    return hmac.digest(key, json.dumps(account, separators=(",", ":")).encode("ascii"), "sha256")


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _uid_valid(value: object) -> bool:
    return type(value) is int and 0 < value <= 4_294_967_295


def bind_live_pdf_previews(messages: list[dict]) -> None:
    """Add verified preview rows in-place, from observed locations only."""
    key = _signing_key()
    now = int(time.time())
    for message in messages:
        previews = message["pdf_previews"] = []
        candidates = message.pop("_live_pdf_candidates", None)
        observed = message.get("observed_location")
        if not candidates or not isinstance(observed, dict):
            continue
        folder, validity, uid = (observed.get(field) for field in ("folder", "uid_validity", "uid"))
        if (
            not isinstance(folder, str) or not _FOLDER.fullmatch(folder)
            or not _uid_valid(validity) or not _uid_valid(uid)
            or (folder, uid) != (message.get("folder"), message.get("uid"))
        ):
            continue
        original_sha256, parts = candidates
        for display_index, part_id, filename in parts:
            payload = json.dumps(
                [now, folder, validity, uid, original_sha256, part_id], separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")
            binding = _encode(payload + hmac.digest(key, payload, "sha256"))
            if len(binding) <= LIVE_PDF_BINDING_MAX_LENGTH:
                previews.append({
                    "binding": binding, "part_id": part_id, "filename": filename,
                    "display_index": display_index, "original_sha256": original_sha256,
                })


def read_live_pdf_binding(binding: str) -> LivePDFReference | None:
    if not _BINDING.fullmatch(binding):
        return None
    try:
        encoded = binding.encode("ascii")
        signed = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
        if len(signed) <= 32 or _encode(signed) != binding:
            return None
        payload, signature = signed[:-32], signed[-32:]
        if not hmac.compare_digest(signature, hmac.digest(_signing_key(), payload, "sha256")):
            return None
        issued, folder, validity, uid, digest, part_id = json.loads(payload)
        if (
            type(issued) is int and 0 <= int(time.time()) - issued < LIVE_PDF_TTL
            and isinstance(folder, str) and _FOLDER.fullmatch(folder)
            and _uid_valid(validity) and _uid_valid(uid)
            and isinstance(digest, str) and is_original_sha256(digest)
            and type(part_id) is int and 0 <= part_id < MAX_MIME_PARTS
        ):
            return LivePDFReference(folder, validity, uid, digest, part_id)
    except (ValueError, TypeError, RecursionError):
        pass
    return None


def decode_live_pdf(raw: bytes, reference: LivePDFReference) -> tuple[str, bytes] | None:
    if hashlib.sha256(raw).hexdigest() != reference.original_sha256 or _line_breaks(raw) > MAX_MIME_LINES:
        return None
    try:
        for item in attachment_parts(_parse_original(raw)):
            if item.part_id == reference.part_id:
                payload = pdf_payload(item)
                return (item.filename, payload) if payload is not None else None
    except _MIME_ERRORS:
        pass
    return None
