from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZIP_DEFLATED, ZipFile

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace, workspace_pdf
from src.mail import archive_attachments, live_attachments, live_pdf
from src.mail.folder_browse import BODY_LIMIT, parse_folder_messages
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient

UID = 17
EPOCH = 23
FOLDER = "Входящие/Документы"
LOCATION = {"folder": FOLDER, "uid_validity": EPOCH, "uid": UID}
API = "/api/workspace/folders/attachments"
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PDF = b"%PDF-1.7\nsynthetic document\n%%EOF\n"
CSV = "код,количество\r\nAB12,72\r\n".encode()


def office_document(extension, *, macro=False):
    """Build standards-shaped OPC documents with actual Word/Excel content."""
    ns = "http://schemas.openxmlformats.org"
    package = ns + "/package/2006"
    relationship = ns + "/officeDocument/2006/relationships"
    if extension == "docx":
        main = "word/document.xml"
        family = "wordprocessingml.document"
        contents = {
            main: f'<w:document xmlns:w="{ns}/wordprocessingml/2006/main"><w:body><w:p>'
                  '<w:r><w:t>Fixture document</w:t></w:r></w:p></w:body></w:document>',
        }
        extra_types = ""
    else:
        main = "xl/workbook.xml"
        family = "spreadsheetml.sheet"
        default = f"{ns}/spreadsheetml/2006/main"
        sheet = "xl/worksheets/sheet1.xml"
        extra_types = f'<Override PartName="/{sheet}" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        contents = {
            main: f'<workbook xmlns="{default}" xmlns:r="{relationship}"><sheets>'
                  '<sheet name="Fixture" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{package}/relationships">'
                  f'<Relationship Id="rId1" Type="{relationship}/worksheet" Target="worksheets/sheet1.xml"/>'
                  '</Relationships>',
            sheet: f'<worksheet xmlns="{default}"><sheetData><row r="1"><c r="A1"><v>72</v></c></row>'
                   '</sheetData></worksheet>',
        }
    result = BytesIO()
    with ZipFile(result, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
            f'<Types xmlns="{package}/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/{main}" ContentType="application/vnd.openxmlformats-officedocument.{family}.main+xml"/>'
            f'{extra_types}</Types>')
        archive.writestr("_rels/.rels",
            f'<Relationships xmlns="{package}/relationships">'
            f'<Relationship Id="rId1" Type="{relationship}/officeDocument" Target="{main}"/>'
            '</Relationships>')
        for filename, xml in contents.items():
            archive.writestr(filename, xml)
        if macro:
            archive.writestr("word/vbaProject.bin", b"disallowed OOXML part")
    return result.getvalue()


@pytest.fixture
def docs():
    return office_document("docx"), office_document("xlsx")


def serialized_message(parts, *, large=False):
    message = EmailMessage(policy=policy.SMTP)
    message.set_content("body line " + "z" * 75 + "\n" if not large else ("body line " + "z" * 75 + "\n") * 15000)
    for filename, payload, media_type in parts:
        main, subtype = media_type.split("/", 1)
        message.add_attachment(payload, maintype=main, subtype=subtype, filename=filename)
    return message.as_bytes()


def fetch_literal(raw, *, size=None, uid=UID, section="BODY[]<0>"):
    return [f"1 FETCH ({section} {{{len(raw)}}}".encode(), raw, f" RFC822.SIZE {size or len(raw)} UID {uid})".encode()]


def bind(lines, *, location=LOCATION):
    card, = parse_folder_messages(lines, {UID})
    card.update(folder=FOLDER, observed_location=location, mailbox_locations=[LOCATION])
    live_pdf.bind_live_pdf_previews([card])
    live_attachments.bind_live_attachments([card])
    return card


@pytest.fixture
def live_http(monkeypatch):
    def build(responses, *, folders=1, epoch=EPOCH):
        folder = MailboxFolder(path=FOLDER, wire_name=b"exact-wire-name", delimiter="/", selectable=True)
        low_level = SimpleNamespace(uid=AsyncMock(side_effect=[
            SimpleNamespace(lines=[*lines, b"OK completed"], result="OK") for lines in responses
        ]))
        imap = IMAPClient("synthetic.invalid", 993, "synthetic", "unused")
        imap.client = low_level
        monkeypatch.setattr(imap, "_while_connected", lambda command: command)
        monkeypatch.setattr(imap, "list_folders", AsyncMock(return_value=[folder] * folders))
        monkeypatch.setattr(imap, "examine_folder", AsyncMock(return_value=(epoch, 1)))
        sessions = []

        @asynccontextmanager
        async def local_session():
            sessions.append(True)
            yield imap

        monkeypatch.setattr(workspace, "imap_session", local_session)
        monkeypatch.setattr(workspace.settings, "imap_enabled", True)
        app = FastAPI()
        app.include_router(workspace_pdf.router, prefix="/api/workspace")
        transport = httpx.ASGITransport(app=app)
        return httpx.AsyncClient(transport=transport, base_url="http://localhost"), imap, low_level.uid, sessions, folder

    return build


@pytest.mark.asyncio
async def test_exact_office_bytes_for_same_names_and_utf8_download_headers(live_http, docs):
    docx, xlsx = docs
    raw = serialized_message([
        (None, b"unnamed", "application/octet-stream"),
        ("../Отчёт.docx", docx, DOCX_TYPE),
        ("../Отчёт.docx", b"not an Office document", DOCX_TYPE),
        ("Таблица.xlsx", xlsx, "application/octet-stream"),
        ("Отчёт.csv", CSV, "text/csv"),
        ("Договор.pdf", PDF, "application/pdf"),
        ("danger.html", b"<script>example</script>", "text/html"),
    ])
    card = bind(fetch_literal(raw))
    assert not card["manifest_binding"]
    rows = card["live_attachments"]
    assert [(row["display_index"], row["part_id"]) for row in rows] == [
        (0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 0),
    ]
    assert all(row["original_sha256"] == sha256(raw).hexdigest() for row in rows)
    assert all(live_pdf.read_live_pdf_binding(row["binding"]) is None for row in rows)
    client, imap, fetch, sessions, folder = live_http([fetch_literal(raw)] * len(rows))
    async with client:
        for row, expected, media in zip(rows, [
            docx, b"not an Office document", xlsx, CSV, PDF, b"<script>example</script>", b"unnamed",
        ], [DOCX_TYPE, "application/octet-stream", XLSX_TYPE, "text/csv", "application/pdf",
            "application/octet-stream", "application/octet-stream"], strict=True):
            response = await client.get(f"{API}/{row['binding']}")
            assert response.status_code == 200
            assert response.content == expected
            assert response.headers["content-type"].split(";")[0] == media
            assert response.headers["content-disposition"].startswith("attachment;")
            assert "filename*=UTF-8''" in response.headers["content-disposition"]
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["cache-control"] == "private, no-store"
            if expected == docx:
                assert "filename*=UTF-8''%D0%9E" in response.headers["content-disposition"]
                assert "../" not in response.headers["content-disposition"]
    assert len(sessions) == len(rows)
    assert all(call.args == (folder,) for call in imap.examine_folder.await_args_list)
    assert [call.args for call in fetch.await_args_list] == [
        ("FETCH", str(UID), f"(UID RFC822.SIZE BODY.PEEK[]<0.{len(raw)}>)"),
    ] * len(rows)


@pytest.mark.asyncio
async def test_explicit_manifest_rechecks_prefix_and_binds_full_exact_parts(live_http, docs):
    docx, xlsx = docs
    raw = serialized_message([("late.docx", docx, DOCX_TYPE), ("other.xlsx", xlsx, XLSX_TYPE)], large=True)
    partial = fetch_literal(raw[:BODY_LIMIT], size=len(raw))
    original = fetch_literal(raw)
    card = bind(partial)
    assert card["truncated"] and not card["attachments"] and not card["live_attachments"]
    assert live_attachments.read_live_manifest(card["manifest_binding"]).prefix_sha256 == sha256(raw[:BODY_LIMIT]).hexdigest()
    assert live_attachments.read_live_attachment(card["manifest_binding"]) is None
    client, _, fetch, sessions, _ = live_http([partial, original, partial, original])
    async with client:
        wrong_purpose = await client.get(f"{API}/{card['manifest_binding']}")
        assert wrong_purpose.status_code == 404 and not sessions
        manifest = await client.get(f"{API}/manifest/{card['manifest_binding']}")
        assert manifest.status_code == 200
        assert manifest.headers["cache-control"] == "private, no-store"
        assert manifest.json()["attachments"] == ["late.docx", "other.xlsx"]
        rows = manifest.json()["live_attachments"]
        assert [(row["display_index"], row["part_id"]) for row in rows] == [(0, 0), (1, 1)]
        assert all(row["original_sha256"] == sha256(raw).hexdigest() for row in rows)
        binding = rows[1]["binding"]
        assert (await client.get(f"{API}/manifest/{binding}")).status_code == 404
        response = await client.get(f"{API}/{binding}")
        assert response.status_code == 200 and response.content == xlsx
    assert len(sessions) == 2
    assert [call.args[2] for call in fetch.await_args_list] == [
        f"(UID RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)",
        f"(UID RFC822.SIZE BODY.PEEK[]<0.{len(raw)}>)",
    ] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "wrong-epoch", "ambiguous-folder", "wrong-size", "wrong-uid", "changed-prefix", "ambiguous-literal",
    "changed-between-fetches", "truncated-full", "tampered", "changed-account", "expired",
])
async def test_manifest_fails_closed_before_larger_read_when_proof_invalid(live_http, monkeypatch, case):
    raw = serialized_message([("late.csv", CSV, "text/csv")], large=True)
    card = bind(fetch_literal(raw[:BODY_LIMIT], size=len(raw)))
    prefix = b"X" + raw[1:BODY_LIMIT] if case == "changed-prefix" else raw[:BODY_LIMIT]
    partial = fetch_literal(prefix, size=len(raw) + (case == "wrong-size"), uid=UID + (case == "wrong-uid"))
    if case == "ambiguous-literal":
        partial *= 2
    full = raw[:BODY_LIMIT] if case == "truncated-full" else raw
    if case == "changed-between-fetches":
        full = b"X" + raw[1:]
    client, _, fetch, sessions, _ = live_http(
        [partial, fetch_literal(full, size=len(raw))],
        folders=2 if case == "ambiguous-folder" else 1, epoch=EPOCH + (case == "wrong-epoch"),
    )
    binding = card["manifest_binding"]
    if case == "tampered":
        binding = ("A" if binding[0] != "A" else "B") + binding[1:]
    if case == "changed-account":
        monkeypatch.setattr(workspace.settings, "imap_user", "another-account")
    if case == "expired":
        monkeypatch.setattr(live_attachments, "time", SimpleNamespace(
            time=lambda: live_pdf.time.time() + live_pdf.LIVE_PDF_TTL,
        ))
    async with client:
        response = await client.get(f"{API}/manifest/{binding}")
    assert response.status_code == 404
    assert "content-disposition" not in response.headers
    if case in {"tampered", "changed-account", "expired"}:
        assert not sessions
    if case in {"changed-between-fetches", "truncated-full"}:
        assert fetch.await_count == 2
    elif case in {"wrong-size", "wrong-uid", "changed-prefix", "ambiguous-literal"}:
        assert fetch.await_count == 1
    else:
        fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_download_rejects_same_size_original_replacement(live_http):
    raw = serialized_message([("file.pdf", PDF, "application/pdf")])
    card = bind(fetch_literal(raw))
    replacement = raw.replace(b"body line", b"next line")
    assert raw != replacement and len(raw) == len(replacement)
    client, _, _, _, _ = live_http([fetch_literal(replacement)])
    async with client:
        response = await client.get(f"{API}/{card['live_attachments'][0]['binding']}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_concurrency_limit_rejects_before_opening_an_imap_session(live_http):
    raw = serialized_message([("file.pdf", PDF, "application/pdf")])
    card = bind(fetch_literal(raw))
    client, _, fetch, sessions, _ = live_http([])
    borrowers = [object(), object()]
    for borrower in borrowers:
        workspace_pdf._live_pdf_slots.acquire_on_behalf_of_nowait(borrower)
    try:
        async with client:
            response = await client.get(f"{API}/{card['live_attachments'][0]['binding']}")
    finally:
        for borrower in borrowers:
            workspace_pdf._live_pdf_slots.release_on_behalf_of(borrower)
    assert response.status_code == 503
    assert not sessions
    fetch.assert_not_awaited()


def test_binding_rejects_alias_partial_and_ambiguous_observations():
    raw = serialized_message([("file.pdf", PDF, "application/pdf")])
    assert not bind(fetch_literal(raw), location=None)["live_attachments"]
    assert not bind(fetch_literal(raw), location={**LOCATION, "folder": "Other"})["live_attachments"]
    for lines in [
        fetch_literal(raw, size=len(raw) + 1),
        fetch_literal(raw, section="BODY[]<1>"),
        fetch_literal(raw) * 2,
    ]:
        card = bind(lines)
        assert not card["manifest_binding"] and not card["live_attachments"]


def test_media_type_requires_vetted_extension_and_content(docs):
    docx, xlsx = docs
    media = live_attachments.attachment_media_type
    assert media("report.docx", docx, DOCX_TYPE) == DOCX_TYPE
    assert media("report.xlsx", xlsx, "application/zip") == XLSX_TYPE
    assert media("single-column.csv", b"number\r\n5\r\n", "text/csv") == "text/csv"
    for filename, payload, declaration in [
        ("report.docx", xlsx, DOCX_TYPE), ("report.xlsx", docx, XLSX_TYPE),
        ("report.docm", docx, DOCX_TYPE), ("report.docx", docx, "text/html"),
        ("report.docx", office_document("docx", macro=True), DOCX_TYPE),
        ("report.docx", b"PK\x03\x04" + b"\x00" * 100, DOCX_TYPE),
        ("report.pdf", b"%PDF-1.7\nincomplete", "application/pdf"),
        ("report.csv", b"<html>,evil\n", "text/csv"),
        ("report.csv", CSV + b"\x01", "text/csv"), ("report.svg", b"<svg/>", "image/svg+xml"),
    ]:
        assert media(filename, payload, declaration) == "application/octet-stream"


def test_corrupt_encoding_and_over_limit_part_do_not_get_links(monkeypatch):
    monkeypatch.setattr(archive_attachments, "MAX_ATTACHMENT_BYTES", 10)
    raw = serialized_message([
        ("large.bin", b"This attachment exceeds the test limit", "application/octet-stream"),
        ("broken.bin", b"bad", "application/octet-stream"),
        ("good.bin", b"ok", "application/octet-stream"),
    ]).replace(b"\r\nYmFk\r\n", b"\r\nY!mF=k\r\n")
    card = bind(fetch_literal(raw))
    assert card["attachments"] == ["large.bin", "broken.bin", "good.bin"]
    assert [row["filename"] for row in card["live_attachments"]] == ["good.bin"]
