import asyncio
import base64
import re
import struct
from contextlib import asynccontextmanager
from hashlib import sha256
from io import BytesIO
from tempfile import TemporaryFile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZIP_STORED, ZipFile

import aioimaplib
import httpx
import pytest
from fastapi import FastAPI, HTTPException

from src.api import workspace, workspace_pdf
from src.mail import imap_client, live_attachment_sections, live_attachments
from src.mail.folder_browse import BODY_LIMIT, parse_folder_messages
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient, _FolderProtocol
from src.mail.imap_sections import MAX_MESSAGE_SIZE, SECTION_CHUNK_BYTES, parse_body_structure

UID, EPOCH = 17, 23
FOLDER = "Входящие/Вложения"
SIZE = 192 * 1024 * 1024
API = "/folders/attachments"
REQUEST = re.compile(r"\(UID RFC822.SIZE BODY.PEEK\[(.*)\]<(\d+)\.(\d+)>\)")
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PREFIX = (
    b'Subject: Large original\r\nContent-Type: multipart/mixed; boundary="fixture"\r\n\r\n'
    b'--fixture\r\nContent-Type: text/plain\r\n\r\n'
    + (b"preview line\r\n" * (BODY_LIMIT // 14 + 1))
)[:BODY_LIMIT]


def fetch_literal(section, start, raw, *, size=SIZE, uid=UID):
    return [f"1 FETCH (RFC822.SIZE {size} BODY[{section}]<{start}> {{{len(raw)}}}".encode(), raw, f" UID {uid})".encode()]


def manifest_capability(*, size=SIZE):
    card, = parse_folder_messages(fetch_literal("", 0, PREFIX, size=size), {UID})
    card.update(folder=FOLDER, observed_location={"folder": FOLDER, "uid_validity": EPOCH, "uid": UID})
    live_attachments.bind_live_attachments([card])
    assert card["truncated"] and not card["live_attachments"]
    return card["manifest_binding"]


class SyntheticMailbox:
    def __init__(self, parts, *, mode=None, size=SIZE, nested=False):
        self.parts = parts
        self.size = size
        self.nested = nested
        self.mode = mode
        self.commands = []

    def _numbers(self):
        return [f"2.{index}" if self.nested else str(index + 1) for index in range(1, len(self.parts) + 1)]

    def _structure(self):
        leaves = []
        for content_type, filename, cte, encoded, octets in self.parts:
            main, sub = content_type.split("/")
            count = len(encoded) if octets is None else octets
            lines = " 1" if main == "text" else ""
            leaves.append(f'("{main}" "{sub}" NIL NIL NIL "{cte}" {count}{lines} NIL ("ATTACHMENT" ("FILENAME" "{filename}")) NIL NIL)')
        text = '("TEXT" "PLAIN" NIL NIL NIL "7BIT" 9000000 1 NIL NIL NIL NIL)'
        concat = "".join(leaves)
        if self.nested:
            concat = f'({concat}"MIXED" ("BOUNDARY" "inner") NIL NIL NIL)'
        return [f'1 FETCH (BODYSTRUCTURE ({text}{concat}"MIXED" ("BOUNDARY" "fixture") NIL NIL NIL) RFC822.SIZE {self.size} UID {UID})'.encode()]

    async def uid(self, command, uid, attrs):
        assert (command, uid) == ("FETCH", str(UID))
        self.commands.append(attrs)
        if attrs == "(UID RFC822.SIZE BODYSTRUCTURE)":
            lines = self._structure()
            if self.mode == "changed-structure":
                lines = [line.replace(b"9000000", b"9000001") for line in lines]
            if self.mode == "duplicate-structure":
                lines *= 2
        else:
            match = REQUEST.fullmatch(attrs)
            assert match
            section, origin, count = match[1], int(match[2]), int(match[3])
            if not section:
                assert origin == 0 and count == BODY_LIMIT  # No full original read.
                raw = PREFIX if self.mode != "changed-prefix" else b"X" + PREFIX[1:]
                lines = fetch_literal(section, origin, raw, size=self.size)
            else:
                name = section.removesuffix(".MIME")
                content_type, filename, cte, encoded, _ = self.parts[self._numbers().index(name)]
                if section.endswith(".MIME"):
                    assert origin == 0 and count == 16 * 1024
                    filename = "changed.pdf" if self.mode == "changed-header" else filename
                    raw = (
                        f'Content-Type: {content_type}\r\nContent-Disposition: attachment; filename="{filename}"\r\n'
                        f"Content-Transfer-Encoding: {cte}\r\n\r\n"
                    ).encode()
                    lines = fetch_literal(section, origin, raw, size=self.size)
                else:
                    assert 0 < count <= SECTION_CHUNK_BYTES
                    raw = encoded[origin:origin + count]
                    wrong_offset = self.mode == "wrong-offset" and origin > 0
                    if self.mode == "truncated" and origin + count > len(encoded):
                        raw = raw[:-1]
                    lines = fetch_literal(
                        section if self.mode != "wrong-section" else "1", origin + wrong_offset, raw,
                        size=self.size + (self.mode == "wrong-size"), uid=UID + (self.mode == "wrong-uid"),
                    )
                    if self.mode == "duplicate":
                        lines *= 2
        return SimpleNamespace(result="OK", lines=[*lines, b"OK complete"])


@pytest.fixture
def http(monkeypatch):
    def build(mailbox, *, epoch=EPOCH):
        folder = MailboxFolder(path=FOLDER, wire_name=b"exact-wire", delimiter="/", selectable=True)
        imap = IMAPClient("synthetic.invalid", 993, "synthetic", "unused")
        imap.client = mailbox
        monkeypatch.setattr(imap, "_while_connected", lambda command: command)
        monkeypatch.setattr(imap, "list_folders", AsyncMock(return_value=[folder]))
        monkeypatch.setattr(imap, "examine_folder", AsyncMock(return_value=(epoch, 1)))
        monkeypatch.setattr(imap, "fetch_live_attachment_original", AsyncMock(side_effect=AssertionError("read whole MIME")))
        spools = []

        def open_file(*args):
            output = TemporaryFile(*args)
            spools.append(output)
            return output

        @asynccontextmanager
        async def session(*, timeout_seconds=20):
            assert timeout_seconds == 180
            yield imap

        monkeypatch.setattr(workspace, "imap_session", session)
        monkeypatch.setattr(workspace.settings, "imap_enabled", True)
        monkeypatch.setattr(workspace_pdf, "TemporaryFile", open_file)
        app = FastAPI()
        app.include_router(workspace_pdf.router)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost"), spools

    return build


def large_document(extension, data_size=25 * 1024 * 1024):
    if extension == "pdf":
        return "application/pdf", b"%PDF-1.7\r\n" + b"x" * data_size + b"\r\n%%EOF\r\n"
    target = BytesIO()
    with ZipFile(target, "w", compression=ZIP_STORED) as package:
        package.writestr("[Content_Types].xml", (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>'
        ))
        package.writestr("_rels/.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship '
            'Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>'
        ))
        package.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
        package.writestr("word/media/large.bin", b"x" * data_size)
    return DOCX, target.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["docx", "pdf"])
async def test_large_docx_pdf_exact_bytes_via_explicit_numeric_sections(http, extension):
    content_type, payload = large_document(extension)
    filename = f"same.{extension}"
    encoded = base64.encodebytes(payload).replace(b"\n", b"\r\n")
    assert len(encoded) > 32 * 1024 * 1024
    mailbox = SyntheticMailbox([(content_type, filename, "BASE64", encoded, None)], nested=True)
    client, spools = http(mailbox)
    async with client:
        manifest = await client.get(f"{API}/manifest/{manifest_capability()}")
        assert manifest.status_code == 200
        assert manifest.json()["attachments"] == [filename]
        assert len(mailbox.commands) == 3 and "[2.1.MIME]" in mailbox.commands[-1] and not spools
        row, = manifest.json()["live_attachments"]
        assert row["part_id"] == 0 == row["display_index"]
        assert re.fullmatch(r"[0-9a-f]{64}", row["section_version"]) and "original_sha256" not in row
        response = await client.get(f"{API}/{row['binding']}")
        assert response.status_code == 200 and response.headers["content-type"] == content_type
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["content-disposition"].startswith("attachment;")
        assert int(response.headers["content-length"]) == len(payload)
        assert sha256(response.content).digest() == sha256(payload).digest()
    requests = [REQUEST.fullmatch(line) for line in mailbox.commands[6:]]
    assert len(requests) > 32 and all(req[1] == "2.1" for req in requests)
    assert [int(req[2]) for req in requests] == list(range(0, len(encoded), SECTION_CHUNK_BYTES - 1))
    assert int(requests[-1][2]) + int(requests[-1][3]) == len(encoded) + 1
    assert len(spools) == 1 and spools[0].closed


@pytest.mark.asyncio
async def test_unavailable_part_keeps_label_and_duplicate_names_are_section_specific(http):
    parts = [
        ("text/plain", "same.txt", "7BIT", b"first", None),
        ("text/plain", "same.txt", "7BIT", b"unrequested", live_attachment_sections.MAX_SECTION_FILE_BYTES + 1),
        ("text/plain", "same.txt", "7BIT", b"third", None),
    ]
    mailbox = SyntheticMailbox(parts, nested=True)
    client, _ = http(mailbox)
    async with client:
        manifest = (await client.get(f"{API}/manifest/{manifest_capability()}")).json()
        assert manifest["attachments"] == ["same.txt"] * 3
        assert manifest["unavailable_attachments"] == [{"display_index": 1, "reason": "too-large"}]
        rows = manifest["live_attachments"]
        assert [(row["part_id"], row["display_index"]) for row in rows] == [(0, 0), (2, 2)]
        assert rows[0]["section_version"] != rows[1]["section_version"]
        for row, expected in zip(rows, (b"first", b"third"), strict=True):
            assert (await client.get(f"{API}/{row['binding']}")).content == expected
    assert not any("[2.2]" in command for command in mailbox.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "changed-prefix", "changed-structure", "changed-header", "duplicate-structure", "wrong-uid", "wrong-size",
    "wrong-section", "wrong-offset", "duplicate", "truncated", "surplus", "invalid-encoding", "wrong-account",
    "expired",
])
async def test_stale_or_corrupt_data_never_starts_a_download(http, monkeypatch, mode):
    encoded = base64.b64encode(b"a" * (SECTION_CHUNK_BYTES + 8))
    mailbox = SyntheticMailbox([("application/pdf", "doc.pdf", "BASE64", encoded, None)])
    client, spools = http(mailbox)
    async with client:
        manifest = (await client.get(f"{API}/manifest/{manifest_capability()}")).json()
        binding = manifest["live_attachments"][0]["binding"]
        mailbox.mode = mode
        if mode in {"surplus", "invalid-encoding"}:
            mailbox.parts[0] = ("application/pdf", "doc.pdf", "BASE64",
                                encoded + b"X" if mode == "surplus" else encoded[:-1] + b"!",
                                len(encoded))
        if mode == "wrong-account":
            monkeypatch.setattr(workspace.settings, "imap_user", "different-account")
        if mode == "expired":
            now = live_attachments.time.time()
            monkeypatch.setattr(live_attachments, "time", SimpleNamespace(time=lambda: now + live_attachments.LIVE_PDF_TTL))
        response = await client.get(f"{API}/{binding}")
        assert response.status_code == 404 and "content-disposition" not in response.headers
        if mode in {"wrong-account", "expired"}:
            assert len(mailbox.commands) == 3
        if mode.startswith("changed-") or mode == "duplicate-structure":
            assert not spools and not any("[2]" in command for command in mailbox.commands)
        assert all(spool.closed for spool in spools)


@pytest.mark.asyncio
async def test_decoded_limit_is_enforced_before_delivery(http, monkeypatch):
    part = ("application/pdf", "big.pdf", "BASE64", base64.b64encode(b"x" * 100), None)
    mailbox = SyntheticMailbox([part])
    client, spools = http(mailbox)
    monkeypatch.setattr(live_attachment_sections, "MAX_SECTION_FILE_BYTES", 99)
    async with client:
        manifest = (await client.get(f"{API}/manifest/{manifest_capability()}")).json()
        response = await client.get(f"{API}/{manifest['live_attachments'][0]['binding']}")
        assert response.status_code == 404 and "content-disposition" not in response.headers
    assert len(spools) == 1 and spools[0].closed


def test_structure_literals_and_bounds():
    lines = [
        b'1 FETCH (UID 17 BODYSTRUCTURE ("APPLICATION" "PDF" NIL NIL NIL "BASE64" 123 NIL ("ATTACHMENT" ("FILENAME" {6}',
        b"a()*.p",
        b')) NIL NIL) RFC822.SIZE 40000000)',
    ]
    structure = parse_body_structure(lines, UID, 40_000_000)
    assert structure and structure.attachments[0].number == "1" and structure.attachments[0].top_level
    assert parse_body_structure([*lines, b"1 FETCH (UID 17)"], UID, 40_000_000) is None
    assert parse_body_structure([lines[0], b"x" * 8193, lines[2]], UID, 40_000_000) is None
    assert parse_body_structure([b"1 FETCH (BODYSTRUCTURE " + b"(" * 100 + b")" * 100 + b")"], UID, SIZE) is None
    assert manifest_capability(size=MAX_MESSAGE_SIZE + 1) is None


@pytest.mark.asyncio
async def test_protocol_aborts_unbounded_literal_before_aioimaplib_appends_it():
    protocol = _FolderProtocol(asyncio.get_running_loop(), None)
    protocol.transport = Mock()
    protocol.section_budget = 4096
    protocol.section_literal_limit = 128
    protocol.data_received(b"* 1 FETCH (BODY[2]<0> {100000000}\r\n")
    protocol.transport.abort.assert_called_once()
    assert protocol.current_command is None


@pytest.mark.asyncio
async def test_uid_section_methods_parse_fragmented_wire_without_mutating_quoted_strings():
    event_loop = asyncio.get_running_loop()
    protocol = _FolderProtocol(event_loop, None)
    protocol.transport = Mock()
    protocol.state = aioimaplib.SELECTED
    imap = IMAPClient("synthetic.invalid", 993, "synthetic", "unused")

    async def uid(*args):
        return await protocol.uid(*args, timeout=1)

    imap.client = SimpleNamespace(uid=uid, protocol=protocol)
    header = b'Content-Type: application/pdf\r\nContent-Disposition: attachment; filename="a* b(p"\r\n\r\n'

    def write(frame):
        tag, verb, operation, uid, attrs = frame.rstrip(b"\r\n").split(b" ", 4)
        assert (verb, operation, uid) == (b"UID", b"FETCH", b"17")
        if attrs == b"(UID RFC822.SIZE BODYSTRUCTURE)":
            packets = [
                b'* 1 FETCH (UID 17 BODYSTRUCTURE ("APPLICATION" "PDF" NIL NIL NIL "7BIT" 3 NIL ("ATTACHMENT" ("FILENAME" {6}\r\n',
                b"a* ", b"b(p",
                f')) NIL NIL) RFC822.SIZE {SIZE})\r\n'.encode(),
            ]
        elif attrs.startswith(b"(UID RFC822.SIZE BODY.PEEK[HEADER]"):
            packets = [f"* 1 FETCH (BODY[HEADER]<0> {{{len(header)}}}\r\n".encode(), header[:30], header[30:],
                       f" UID 17 RFC822.SIZE {SIZE})\r\n".encode()]
        else:
            assert attrs == b"(UID RFC822.SIZE BODY.PEEK[1]<0.4>)"
            packets = [f"* 1 FETCH (RFC822.SIZE {SIZE} UID 17 BODY[1]<0> {{3}}\r\n".encode(), b"a()", b")\r\n"]
        for packet in (*packets, tag + b" OK complete\r\n"):
            event_loop.call_soon(protocol.data_received, packet)

    protocol.transport.write.side_effect = write
    structure = await imap.fetch_large_attachment_structure(UID, SIZE)
    item, = structure.attachments
    assert item.number == "1" and item.top_level
    assert await imap.fetch_large_attachment_header(UID, SIZE, "1", top_level=True) == header
    assert await imap.fetch_large_attachment_chunk(UID, SIZE, "1", 0, 3, final=True) == b"a()"
    protocol.transport.abort.assert_not_called()


def test_quoted_printable_handles_split_line_and_rejects_missing_end():
    target = BytesIO()
    decoder = live_attachment_sections.SectionDecoder("quoted-printable", target)
    for chunk in (b"caf=C3=", b"\r", b"\n=A9\r\nend", b"=21"):
        decoder.feed(chunk)
    assert decoder.finish() == len(b"caf\xc3\xa9\r\nend!")
    assert target.getvalue() == b"caf\xc3\xa9\r\nend!"
    for corrupt in (b"tail=\r\n", b"tail=A", b"tail=ZQ"):
        with pytest.raises(live_attachment_sections.InvalidAttachment):
            decoder = live_attachment_sections.SectionDecoder("quoted-printable", BytesIO())
            decoder.feed(corrupt)
            decoder.finish()


@pytest.mark.asyncio
async def test_download_closes_spool_and_releases_slot_when_client_disconnects(http):
    mailbox = SyntheticMailbox([("text/plain", "file.txt", "7BIT", b"example", None)])
    client, spools = http(mailbox)
    async with client:
        manifest = (await client.get(f"{API}/manifest/{manifest_capability()}")).json()
        response = await workspace_pdf.get_live_attachment(manifest["live_attachments"][0]["binding"])

    started = asyncio.Event()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body":
            started.set()
            await asyncio.Future()

    await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
    assert started.is_set()
    assert len(spools) == 1 and spools[0].closed
    assert workspace_pdf._live_pdf_slots.borrowed_tokens == 0


@pytest.mark.parametrize("marker", ["locator", "sentinels"])
def test_zip64_document_is_octet_stream_before_zipfile_reads_central_directory(monkeypatch, marker):
    _, raw = large_document("docx", 10)
    eocd = raw.rindex(b"PK\x05\x06")
    _, _, _, count, _, cd_size, cd_offset, _ = struct.unpack_from("<4s4H2IH", raw, eocd)
    if marker == "locator":
        oversized_cd = 256 * 1024 * 1024
        zip64_end = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, oversized_cd, cd_offset)
        locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, eocd, 1)
        classic = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, count, count, cd_size + len(zip64_end + locator), cd_offset, 0)
        raw = raw[:eocd] + zip64_end + locator + classic
    else:
        classic = struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
        raw = raw[:eocd] + classic
    zipfile_reader = Mock(side_effect=AssertionError("ZIP64 reached zipfile metadata parser"))
    monkeypatch.setattr(live_attachments.zipfile, "ZipFile", zipfile_reader)
    assert live_attachments._section_media_type("file.docx", len(raw), DOCX, BytesIO(raw)) == "application/octet-stream"
    zipfile_reader.assert_not_called()


@pytest.mark.asyncio
async def test_command_deadline_aborts_transport(monkeypatch):
    monkeypatch.setattr(imap_client, "_SECTION_COMMAND_TIMEOUT_SECONDS", 0.01)
    protocol = _FolderProtocol(asyncio.get_running_loop(), None)
    protocol.transport = Mock()
    imap = IMAPClient("synthetic.invalid", 993, "synthetic", "unused")

    async def never_returns(*args):
        await asyncio.Future()

    imap.client = SimpleNamespace(uid=never_returns, protocol=protocol)
    with pytest.raises(TimeoutError):
        await imap.fetch_large_attachment_chunk(UID, SIZE, "2", 0, 4, final=True)
    protocol.transport.abort.assert_called_once()
    assert protocol.section_budget is None


@pytest.mark.asyncio
async def test_workspace_imap_session_deadline_includes_connect(monkeypatch):
    async def slow_connect(**kwargs):
        assert kwargs == {"select_mailbox": False}
        await asyncio.Future()

    imap = SimpleNamespace(connect=slow_connect, disconnect=AsyncMock())
    monkeypatch.setattr(workspace, "IMAPClient", lambda *args: imap)
    with pytest.raises(HTTPException) as error:
        async with workspace.imap_session(timeout_seconds=0.01):
            pytest.fail("should time out before yielding connected client")
    assert error.value.status_code == 503
    imap.disconnect.assert_awaited_once()
