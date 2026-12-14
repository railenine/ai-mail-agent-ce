"""Read-only capabilities for the exact original MIME of a live message."""

import base64
import codecs
import csv
import hashlib
import hmac
import json
import re
import struct
import time
import zipfile
import zlib
from dataclasses import dataclass
from io import BytesIO, StringIO
from xml.etree import ElementTree

from src.mail.archive_attachments import (
    MAX_MIME_LINES,
    MAX_MIME_PARTS,
    MAX_ORIGINAL_BYTES,
    _line_breaks,
    _parse_original,
    attachment_parts,
    is_original_sha256,
    payload_is_downloadable,
)
from src.mail.imap_sections import MAX_MESSAGE_SIZE, SECTION, SECTION_CHUNK_BYTES
from src.mail.live_attachment_sections import (
    ENCODINGS,
    MAX_DISCOVERY_ATTACHMENTS,
    MAX_FILENAME_BYTES,
    InvalidAttachment,
    SectionDecoder,
    section_attachment,
    spool_io,
)
from src.mail.live_pdf import (
    LIVE_PDF_BINDING_MAX_LENGTH,
    LIVE_PDF_TTL,
    _BINDING,
    _FOLDER,
    _MIME_ERRORS,
    _PDF_HEADER,
    _encode,
    _signing_key,
    _uid_valid,
)

LIVE_BODY_PREFIX_BYTES = 1_048_576
_MANIFEST = "workspace-live-attachment-manifest-v1"
_DOWNLOAD = "workspace-live-attachment-download-v1"
_SECTION_DOWNLOAD = "workspace-live-attachment-section-v1"
_CONTEXT = "workspace-live-attachment-context-v1"
_OCTET_STREAM = "application/octet-stream"
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_BAD_QP = re.compile(r"=(?![0-9A-Fa-f]{2}|\r?\n)")
_OFFICE = {
    "docx": (
        "word/document.xml", "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "xlsx": (
        "xl/workbook.xml", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "pptx": (
        "ppt/presentation.xml", "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
}
_TYPE_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OFFICE_REL_TYPES = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
}


@dataclass(frozen=True)
class LiveManifest:
    folder: str
    uid_validity: int
    uid: int
    original_size: int
    prefix_sha256: str | None


@dataclass(frozen=True)
class LiveAttachment(LiveManifest):
    original_sha256: str
    part_id: int


@dataclass(frozen=True)
class LiveSectionAttachment(LiveManifest):
    section_version: str
    part_id: int
    section: str
    filename: str
    encoding: str


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _attachment_context(location: tuple[str, int, int], version: list) -> str:
    # Distinct, account-scoped key; return only the MAC, never the signed input.
    payload = json.dumps([*location, *version], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.digest(_signing_key(_CONTEXT), payload, "sha256").hex()


def _attachment_location(location: tuple[str, int, int]) -> dict:
    folder, validity, uid = location
    return {"folder": folder, "uid_validity": validity, "uid": uid}


def _prefix_identity(location: tuple[str, int, int], size: int, digest: str | None) -> dict:
    return {
        "attachment_context": _attachment_context(location, ["prefix", digest, size]),
        "attachment_location": _attachment_location(location),
    }


def attachment_server_time() -> int:
    return int(time.time())


def _issue(purpose: str, fields: list) -> tuple[str, int] | None:
    issued_at = int(time.time())
    payload = json.dumps([issued_at, *fields], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    binding = _encode(payload + hmac.digest(_signing_key(purpose), payload, "sha256"))
    return (binding, issued_at + LIVE_PDF_TTL) if len(binding) <= LIVE_PDF_BINDING_MAX_LENGTH else None


def _read(binding: str, purpose: str) -> LiveManifest | None:
    if not _BINDING.fullmatch(binding):
        return None
    try:
        encoded = binding.encode("ascii")
        signed = base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
        if len(signed) <= 32 or _encode(signed) != binding:
            return None
        payload, signature = signed[:-32], signed[-32:]
        if not hmac.compare_digest(signature, hmac.digest(_signing_key(purpose), payload, "sha256")):
            return None
        issued, folder, validity, uid, size, prefix, *rest = json.loads(payload)
        if not (
            type(issued) is int and 0 <= int(time.time()) - issued < LIVE_PDF_TTL
            and isinstance(folder, str) and _FOLDER.fullmatch(folder)
            and _uid_valid(validity) and _uid_valid(uid)
            and type(size) is int and 0 < size <= MAX_MESSAGE_SIZE
            and (isinstance(prefix, str) and is_original_sha256(prefix) if size > LIVE_BODY_PREFIX_BYTES else prefix is None)
        ):
            return None
        if purpose == _MANIFEST and not rest and prefix is not None:
            return LiveManifest(folder, validity, uid, size, prefix)
        if purpose == _DOWNLOAD and size <= MAX_ORIGINAL_BYTES and len(rest) == 2:
            digest, part_id = rest
            if isinstance(digest, str) and is_original_sha256(digest) and type(part_id) is int and 0 <= part_id < MAX_MIME_PARTS:
                return LiveAttachment(folder, validity, uid, size, prefix, digest, part_id)
        if purpose == _SECTION_DOWNLOAD and size > MAX_ORIGINAL_BYTES and len(rest) == 5:
            version, part_id, section, filename, encoding = rest
            if (
                isinstance(version, str) and is_original_sha256(version)
                and type(part_id) is int and 0 <= part_id < MAX_DISCOVERY_ATTACHMENTS
                and isinstance(section, str) and SECTION.fullmatch(section)
                and isinstance(filename, str) and 0 < len(filename.encode("utf-8")) <= MAX_FILENAME_BYTES
                and isinstance(encoding, str) and encoding in ENCODINGS
            ):
                return LiveSectionAttachment(folder, validity, uid, size, prefix, version, part_id, section, filename, encoding)
    except (ValueError, TypeError, RecursionError):
        pass
    return None


def read_live_manifest(binding: str) -> LiveManifest | None:
    return _read(binding, _MANIFEST)


def read_live_attachment(binding: str) -> LiveAttachment | LiveSectionAttachment | None:
    return _read(binding, _DOWNLOAD) or _read(binding, _SECTION_DOWNLOAD)


def _payload(item) -> bytes | None:
    part = item.part
    if not item.downloadable or part.defects or len(part.get_all("Content-Transfer-Encoding", [])) > 1:
        return None
    encoding = str(part.get("Content-Transfer-Encoding", "7bit")).strip().lower()
    if encoding not in {"base64", "quoted-printable", "7bit", "8bit", "binary"}:
        return None
    if encoding == "quoted-printable":
        encoded = part.get_payload()
        if not isinstance(encoded, str) or _BAD_QP.search(encoded):
            return None
    payload = part.get_payload(decode=True)
    return payload if payload_is_downloadable(part, payload) else None


def _eligible(message):
    # Defective container boundaries can make the allegedly exact part include
    # unrelated bytes. Fail closed rather than publishing links for such a tree.
    if any(part.defects for part in message.walk()):
        return []
    return [item for item in attachment_parts(message) if _payload(item) is not None]


def live_attachment_candidates(message, raw: bytes, displayed: list[tuple]):
    """Match labels by MIME object identity, never by sender-supplied filenames."""
    try:
        positions = {id(part): index for index, (part, _) in enumerate(displayed)}
        parts = [(positions.get(id(item.part)), item.part_id, item.filename) for item in _eligible(message)]
    except _MIME_ERRORS:
        return None
    return (_sha256(raw), len(raw), parts) if parts else None


def _download_row(
    location: list, digest: str, part_id: int, filename: str, display_index: int,
) -> tuple[dict, int] | None:
    issued = _issue(_DOWNLOAD, [*location, digest, part_id])
    if issued is None:
        return None
    binding, expires_at = issued
    return {
        "binding": binding, "display_index": display_index, "filename": filename,
        "part_id": part_id, "original_sha256": digest,
    }, expires_at


def bind_live_attachments(messages: list[dict]) -> None:
    for message in messages:
        rows = message["live_attachments"] = []
        message["manifest_binding"] = None
        message["attachment_context"] = None
        message["attachment_location"] = None
        message["attachment_expires_at"] = None
        candidates = message.pop("_live_attachment_candidates", None)
        prefix = message.pop("_live_attachment_prefix", None)
        observed = message.get("observed_location")
        if not isinstance(observed, dict):
            continue
        folder, validity, uid = (observed.get(field) for field in ("folder", "uid_validity", "uid"))
        if (
            not isinstance(folder, str) or not _FOLDER.fullmatch(folder)
            or not _uid_valid(validity) or not _uid_valid(uid)
            or (folder, uid) != (message.get("folder"), message.get("uid"))
        ):
            continue
        location = (folder, validity, uid)
        if prefix:
            size, prefix_sha256 = prefix
            issued = _issue(_MANIFEST, [*location, size, prefix_sha256])
            if issued is not None:
                message["manifest_binding"], message["attachment_expires_at"] = issued
                message.update(_prefix_identity(location, size, prefix_sha256))
        elif candidates:
            digest, size, parts = candidates
            expiries = []
            labels = message["attachments"]
            for position, part_id, filename in parts:
                issued = _download_row(
                    [*location, size, None], digest, part_id, filename,
                    len(labels) if position is None else position,
                )
                if issued is not None:
                    row, expires_at = issued
                    if position is None:
                        labels.append(filename)
                    rows.append(row)
                    expiries.append(expires_at)
            rows.sort(key=lambda row: row["display_index"])
            if expiries:
                message["attachment_expires_at"] = min(expiries)
                message["attachment_context"] = _attachment_context(location, ["full", digest])
                message["attachment_location"] = _attachment_location(location)
    if messages:
        server_time = attachment_server_time()
        for message in messages:
            message["attachment_server_time"] = server_time


def manifest_prefix(raw: bytes, size: int) -> tuple[int, str] | None:
    if len(raw) == LIVE_BODY_PREFIX_BYTES < size <= MAX_MESSAGE_SIZE:
        return size, _sha256(raw)
    return None


def _complete(raw: bytes, reference: LiveManifest) -> bool:
    return (
        len(raw) == reference.original_size <= MAX_ORIGINAL_BYTES
        and _line_breaks(raw) <= MAX_MIME_LINES
        and (reference.prefix_sha256 is None or _sha256(raw[:LIVE_BODY_PREFIX_BYTES]) == reference.prefix_sha256)
    )


def _manifest_identity(reference: LiveManifest) -> dict:
    return _prefix_identity(
        (reference.folder, reference.uid_validity, reference.uid), reference.original_size, reference.prefix_sha256,
    )


def build_manifest(raw: bytes, reference: LiveManifest) -> dict | None:
    if not _complete(raw, reference):
        return None
    rows, expiries = [], []
    try:
        digest = _sha256(raw)
        location = [reference.folder, reference.uid_validity, reference.uid, reference.original_size, reference.prefix_sha256]
        for item in _eligible(_parse_original(raw)):
            issued = _download_row(location, digest, item.part_id, item.filename, len(rows))
            if issued is not None:
                row, expires_at = issued
                rows.append(row)
                expiries.append(expires_at)
    except _MIME_ERRORS:
        return None
    return {
        "attachments": [row["filename"] for row in rows], "live_attachments": rows,
        "attachment_expires_at": min(expiries, default=None),
        **_manifest_identity(reference),
    }


def decode_live_attachment(raw: bytes, reference: LiveAttachment) -> tuple[str, bytes, str] | None:
    if not _complete(raw, reference) or _sha256(raw) != reference.original_sha256:
        return None
    try:
        message = _parse_original(raw)
        if any(part.defects for part in message.walk()):
            return None
        for item in attachment_parts(message):
            if item.part_id == reference.part_id:
                payload = _payload(item)
                if payload is not None:
                    content_types = item.part.get_all("Content-Type", [])
                    declared = item.part.get_content_type() if len(content_types) == 1 else None
                    media_type = (
                        attachment_media_type(item.filename, payload, declared) if len(content_types) <= 1
                        else _OCTET_STREAM
                    )
                    return item.filename, payload, media_type
                break
    except _MIME_ERRORS:
        pass
    return None


async def verified_section_structure(client, reference: LiveManifest):
    if reference.prefix_sha256 is None or not await client.fetch_large_attachment_prefix(
        reference.uid, reference.original_size, reference.prefix_sha256,
    ):
        return None
    return await client.fetch_large_attachment_structure(reference.uid, reference.original_size)


async def _read_section_metadata(client, reference, structure, part_id):
    section = structure.attachments[part_id]
    raw = await client.fetch_large_attachment_header(
        reference.uid, reference.original_size, section.number, top_level=section.top_level,
    )
    if raw is not None:
        return section_attachment(raw, structure.digest, section, part_id)
    return None


async def build_section_manifest(client, reference: LiveManifest) -> dict | None:
    structure = await verified_section_structure(client, reference)
    if structure is None or len(structure.attachments) > MAX_DISCOVERY_ATTACHMENTS:
        return None
    labels, rows, unavailable, expiries = [], [], [], []
    for part_id in range(len(structure.attachments)):
        item = await _read_section_metadata(client, reference, structure, part_id)
        if item is None:
            # Do not let incomplete/malformed metadata look like an empty manifest.
            return None
        display_index = len(labels)
        labels.append(item.filename)
        if reason := item.unavailable_reason():
            unavailable.append({"display_index": display_index, "reason": reason})
            continue
        issued = _issue(_SECTION_DOWNLOAD, [
            reference.folder, reference.uid_validity, reference.uid, reference.original_size, reference.prefix_sha256,
            item.version, part_id, item.section.number, item.filename, item.section.encoding,
        ])
        if issued is None:
            return None
        binding, expires_at = issued
        rows.append({
            "binding": binding, "display_index": display_index, "filename": item.filename,
            "part_id": part_id, "section_version": item.version,
        })
        expiries.append(expires_at)
    return {
        "attachments": labels, "live_attachments": rows, "unavailable_attachments": unavailable,
        "attachment_expires_at": min(expiries, default=None),
        **_manifest_identity(reference),
    }


async def spool_live_section(client, reference: LiveSectionAttachment, binding: str, open_spool):
    structure = await verified_section_structure(client, reference)
    if structure is None or not reference.part_id < len(structure.attachments) <= MAX_DISCOVERY_ATTACHMENTS:
        return None
    item = await _read_section_metadata(client, reference, structure, reference.part_id)
    if (
        item is None or item.unavailable_reason()
        or (item.version, item.section.number, item.filename, item.section.encoding)
        != (reference.section_version, reference.section, reference.filename, reference.encoding)
        or read_live_attachment(binding) != reference
    ):
        return None
    spool = open_spool()
    decoder = SectionDecoder(reference.encoding, spool)
    try:
        for offset in range(0, item.section.octets, SECTION_CHUNK_BYTES - 1):
            count = min(SECTION_CHUNK_BYTES - 1, item.section.octets - offset)
            chunk = await client.fetch_large_attachment_chunk(
                reference.uid, reference.original_size, reference.section, offset, count,
                final=offset + count == item.section.octets,
            )
            if chunk is None:
                return None
            await spool_io(decoder.feed, chunk)
        length = await spool_io(decoder.finish)
        media_type = await spool_io(_section_media_type, item.filename, length, item.section.media_type, spool)
    except InvalidAttachment:
        return None
    return spool, length, media_type


def _package_xml(package: zipfile.ZipFile, name: str):
    entry = package.getinfo(name)
    if (
        entry.file_size > 64 * 1024 or entry.flag_bits & 1
        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
    ):
        return None
    content = package.read(entry).decode("utf-8-sig")
    # Never hand DTDs/entity declarations to the parser.
    if "<!DOCTYPE" in content or "<!ENTITY" in content:
        return None
    return ElementTree.fromstring(content)


def _office_zip(payload, length: int, extension: str) -> bool:
    # Bound central-directory objects before zipfile materializes them. Only the
    # small package metadata is decompressed; never inflate documents or media.
    # The stdlib consults the ZIP64 locator immediately before this record
    # and can replace the already checked CD size/offset with ZIP64 values.
    # This download can still be handed to the browser as octet-stream.
    tail_start = max(0, length - 65_557 - 20)
    payload.seek(tail_start)
    tail = payload.read(65_557 + 20)
    marker = tail.rfind(b"PK\x05\x06", max(0, len(tail) - 65_557))
    if marker < 0 or len(tail) - marker < 22:
        return False
    offset = tail_start + marker
    _, disk, cd_disk, disk_count, count, cd_size, cd_offset, comment = struct.unpack_from("<4s4H2IH", tail, marker)
    if (
        (marker >= 20 and tail[marker - 20:marker - 16] == b"PK\x06\x07")
        or 0xFFFF in (disk, cd_disk, disk_count, count)
        or 0xFFFFFFFF in (cd_size, cd_offset)
    ):
        return False
    if not (
        disk == cd_disk == 0 and 0 < count == disk_count <= 4096 and cd_size <= 2 * 1024 * 1024
        and cd_offset + cd_size == offset and offset + 22 + comment == length
    ):
        return False
    entry, main_type, _ = _OFFICE[extension]
    try:
        with zipfile.ZipFile(payload) as package:
            names = package.namelist()
            if not (
                len(names) == count == len(set(names)) and entry in names
                and "_rels/.rels" in names and "[Content_Types].xml" in names
                and not any(
                    "vbaproject" in name or "/activex/" in name or "/embeddings/" in name
                    for name in (name.casefold() for name in names)
                )
            ):
                return False
            metadata = _package_xml(package, "[Content_Types].xml")
            relationships = _package_xml(package, "_rels/.rels")
            if metadata is None or relationships is None or metadata.tag != _TYPE_NS + "Types":
                return False
            if any("macroenabled" in item.get("ContentType", "").casefold() for item in metadata):
                return False
            if [
                item.get("ContentType") for item in metadata.findall(_TYPE_NS + "Override")
                if item.get("PartName") == "/" + entry
            ] != [main_type]:
                return False
            return relationships.tag == _REL_NS + "Relationships" and [
                item.get("Target", "").removeprefix("/") for item in relationships.findall(_REL_NS + "Relationship")
                if item.get("Type") in _OFFICE_REL_TYPES and item.get("TargetMode", "Internal") == "Internal"
            ] == [entry]
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, OSError, EOFError, ValueError,
            struct.error, zlib.error, ElementTree.ParseError):
        return False


def _section_media_type(filename: str, length: int, declared: str, spool) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    unspecified = {None, _OCTET_STREAM}
    try:
        header = spool.read(16)
        if extension == "pdf" and declared in unspecified | {"application/pdf"} and _PDF_HEADER.match(header):
            spool.seek(max(length - 2048, 0))
            if spool.read(2048).rstrip().endswith(b"%%EOF"):
                return "application/pdf"
        if (
            extension in _OFFICE and declared in unspecified | {_OFFICE[extension][2], "application/zip"}
            and header.startswith(b"PK\x03\x04") and _office_zip(spool, length, extension)
        ):
            return _OFFICE[extension][2]
        return _OCTET_STREAM
    finally:
        spool.seek(0)


def _text_sample(payload: bytes) -> str | None:
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    sample = ""
    try:
        for start in range(0, len(payload), 64 * 1024):
            text = decoder.decode(payload[start:start + 64 * 1024], final=False)
            if _CONTROL.search(text):
                return None
            if start == 0:
                sample = text
        decoder.decode(b"", final=True)
    except UnicodeError:
        return None
    return sample


def attachment_media_type(filename: str, payload: bytes, declared: str | None = None) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    unspecified = {None, _OCTET_STREAM}
    if (
        extension == "pdf" and declared in unspecified | {"application/pdf"}
        and _PDF_HEADER.match(payload) and payload[-2048:].rstrip().endswith(b"%%EOF")
    ):
        return "application/pdf"
    if (
        extension in _OFFICE and declared in unspecified | {_OFFICE[extension][2], "application/zip"}
        and payload.startswith(b"PK\x03\x04") and _office_zip(BytesIO(payload), len(payload), extension)
    ):
        return _OFFICE[extension][2]
    if (
        (extension == "csv" and declared in unspecified | {"text/csv", "text/plain", "application/csv", "application/vnd.ms-excel"})
        or (extension == "txt" and declared in unspecified | {"text/plain"})
    ):
        sample = _text_sample(payload)
        if sample is not None and not sample.lstrip().startswith("<"):
            if extension == "txt":
                return "text/plain"
            if len(payload) > 64 * 1024:
                end = max(sample.rfind("\n"), sample.rfind("\r"))
                sample = sample[:end + 1]
            for delimiter in (",", ";"):
                try:
                    rows = (row for row in csv.reader(StringIO(sample, newline=""), delimiter=delimiter, strict=True) if row)
                    first = next(rows, [])
                    if (
                        (len(first) > 1 or (declared == "text/csv" and len(first) == 1))
                        and all(len(row) == len(first) for row in rows)
                    ):
                        return "text/csv"
                except csv.Error:
                    continue
    return _OCTET_STREAM
