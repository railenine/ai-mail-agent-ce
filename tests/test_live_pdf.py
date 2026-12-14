from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace, workspace_pdf
from src.mail import live_pdf
from src.mail.folder_browse import BODY_LIMIT, complete_folder_message, parse_folder_messages
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient

UID = 7
EPOCH = 9
FOLDER = "Входящие/Учёт"
LOCATION = {"folder": FOLDER, "uid_validity": EPOCH, "uid": UID}
PDF = b"%PDF-1.7\r\nsynthetic first PDF\r\n%%EOF"
PDF2 = b"%PDF-1.4\nsynthetic second PDF\n%%EOF"


def mime():
    message = EmailMessage(policy=policy.SMTP)
    message.set_content("Body")
    message.add_attachment(b"unnamed MIME slot", maintype="application", subtype="octet-stream")
    message.add_attachment(PDF, maintype="application", subtype="pdf", filename="same.pdf")
    message.add_attachment(b"Not a PDF", maintype="application", subtype="pdf", filename="fake.pdf")
    message.add_attachment(PDF2, maintype="application", subtype="pdf", filename="same.pdf")
    message.add_attachment(PDF, maintype="application", subtype="octet-stream", filename="wrong-type.pdf")
    return message.as_bytes()


def fetch_lines(raw, *, size="", section="BODY[]<0>", uid=UID, metadata_after=False):
    attrs = f"UID {uid}".encode()
    if size is not None:
        attrs += f" RFC822.SIZE {size or len(raw)}".encode()
    literal = f"{section} {{{len(raw)}}}".encode()
    if metadata_after:
        return [b"1 FETCH (" + literal, raw, b" " + attrs + b")"]
    return [b"1 FETCH (" + attrs + b" " + literal, raw, b")"]


def bind(raw, **location):
    message, = parse_folder_messages(fetch_lines(raw, metadata_after=True), {UID})
    message.update(folder=FOLDER, observed_location={**LOCATION, **location})
    live_pdf.bind_live_pdf_previews([message])
    return message


def test_live_slots_preserve_duplicate_names_and_plain_labels():
    raw = mime()
    card = bind(raw)
    assert card["attachments"] == ["same.pdf", "fake.pdf", "same.pdf", "wrong-type.pdf"]
    assert "_live_pdf_candidates" not in card
    assert [(row["display_index"], row["part_id"], row["filename"]) for row in card["pdf_previews"]] == [
        (0, 1, "same.pdf"), (2, 3, "same.pdf"),
    ]
    for entry, expected in zip(card["pdf_previews"], (PDF, PDF2), strict=True):
        ref = live_pdf.read_live_pdf_binding(entry["binding"])
        assert ref == live_pdf.LivePDFReference(FOLDER, EPOCH, UID, sha256(raw).hexdigest(), entry["part_id"])
        assert entry["original_sha256"] == ref.original_sha256
        assert live_pdf.decode_live_pdf(raw, ref) == (entry["filename"], expected)


@pytest.mark.parametrize("attributes", [
    {"size": None}, {"size": 5}, {"size": BODY_LIMIT + 1},
    {"section": "BODY[]<1>"}, {"section": "BODY[]"}, {"section": "BODY[TEXT]<0>"},
])
def test_complete_mime_is_required_on_both_paths(attributes):
    lines = fetch_lines(mime(), **attributes)
    card, = parse_folder_messages(lines, {UID})
    assert card["attachments"]
    assert "_live_pdf_candidates" not in card
    assert complete_folder_message(lines, UID) is None


def test_complete_fetch_rejects_ambiguous_fetch_data():
    raw = mime()
    lines = fetch_lines(raw)
    assert complete_folder_message(lines, UID) == raw
    assert complete_folder_message(lines + lines, UID) is None
    assert complete_folder_message(lines, UID + 1) is None
    ambiguous_attrs = [lines[0].replace(b"RFC822.SIZE", b"UID 7 RFC822.SIZE"), *lines[1:]]
    assert complete_folder_message(ambiguous_attrs, UID) is None
    card, = parse_folder_messages(lines + lines, {UID})
    assert "_live_pdf_candidates" not in card


def test_live_binding_ignores_aliases_and_requires_direct_location():
    message, = parse_folder_messages(fetch_lines(mime()), {UID})
    message.update(folder=FOLDER, move_anchor=LOCATION, mailbox_locations=[LOCATION], image_email_id=42)
    live_pdf.bind_live_pdf_previews([message])
    assert message["pdf_previews"] == []
    assert bind(mime(), uid=UID + 1)["pdf_previews"] == []
    assert bind(mime(), uid_validity=0)["pdf_previews"] == []
    assert bind(mime(), folder="Other")["pdf_previews"] == []


def test_binding_expiry_tamper_and_account_scope(monkeypatch):
    clock = SimpleNamespace(time=lambda: 1000)
    monkeypatch.setattr(live_pdf, "time", clock)
    monkeypatch.setattr(live_pdf.settings, "secret_key", "changeme_secret_key")
    binding = bind(mime())["pdf_previews"][0]["binding"]
    assert len(binding) <= live_pdf.LIVE_PDF_BINDING_MAX_LENGTH
    assert live_pdf.read_live_pdf_binding(binding)
    assert live_pdf.read_live_pdf_binding(("A" if binding[0] != "A" else "B") + binding[1:]) is None
    assert live_pdf.read_live_pdf_binding(binding + "=") is None
    assert live_pdf.read_live_pdf_binding("A" * (live_pdf.LIVE_PDF_BINDING_MAX_LENGTH + 1)) is None
    with monkeypatch.context() as context:
        context.setattr(live_pdf.settings, "imap_user", "other-account@example.test")
        assert live_pdf.read_live_pdf_binding(binding) is None
    clock.time = lambda: 1000 + live_pdf.LIVE_PDF_TTL
    assert live_pdf.read_live_pdf_binding(binding) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "changed", "wrong-epoch", "wrong-uid", "partial", "tampered", "ambiguous"])
async def test_click_uses_exact_one_uid_read_only_peek_and_no_archive(monkeypatch, case):
    raw = mime()
    binding = bind(raw)["pdf_previews"][1]["binding"]
    monkeypatch.setattr(live_pdf.settings, "imap_enabled", True)
    folder = MailboxFolder(path=FOLDER, wire_name=b"wire-name", delimiter="/", selectable=True)
    response_raw = raw.replace(b"\r\nBody\r\n", b"\r\nElse\r\n") if case == "changed" else raw
    uid = UID + 1 if case == "wrong-uid" else UID
    size = len(response_raw) + 1 if case == "partial" else ""
    response_lines = fetch_lines(response_raw, uid=uid, size=size) + [b"OK FETCH complete"]
    low_level = SimpleNamespace(uid=AsyncMock(return_value=SimpleNamespace(lines=response_lines, result="OK")))
    client = IMAPClient("imap.test", 993, "synthetic", "unused")
    client.client = low_level
    monkeypatch.setattr(client, "_while_connected", lambda command: command)
    monkeypatch.setattr(client, "list_folders", AsyncMock(return_value=[folder, folder] if case == "ambiguous" else [folder]))
    monkeypatch.setattr(client, "examine_folder", AsyncMock(return_value=(EPOCH + (case == "wrong-epoch"), 1)))
    sessions = []

    @asynccontextmanager
    async def fake_session():
        sessions.append(True)
        yield client

    monkeypatch.setattr(workspace, "imap_session", fake_session)
    app = FastAPI()
    app.include_router(workspace_pdf.router, prefix="/api/workspace")
    if case == "tampered":
        binding = ("A" if binding[0] != "A" else "B") + binding[1:]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.get(f"/api/workspace/folders/pdf/{binding}")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    if case == "success":
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith("attachment;")
        assert response.content == PDF2
    else:
        assert response.status_code == 404
    assert len(sessions) == (0 if case == "tampered" else 1)
    if case in {"tampered", "ambiguous", "wrong-epoch"}:
        low_level.uid.assert_not_awaited()
    else:
        client.examine_folder.assert_awaited_once_with(folder)
        low_level.uid.assert_awaited_once_with("FETCH", str(UID), f"(UID RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)")
