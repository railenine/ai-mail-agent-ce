"""Exercise the transport boundary with in-memory messages and fake mail servers."""

from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.mail import compose_service as compose
from src.mail.folders import MailboxFolder
from src.mail.html_preview import format_mail_html


@pytest.fixture
def original(monkeypatch):
    monkeypatch.setattr(compose.settings, "smtp_from_address", "me@example.test")
    monkeypatch.setattr(compose.settings, "imap_user", "owner-login")
    message = EmailMessage()
    message["From"] = "Author <author@example.test>"
    message["Reply-To"] = "reply@example.test"
    message["To"] = "me@example.test, team@example.test"
    message["Cc"] = "TEAM@example.test, copy@example.test"
    message["Bcc"] = "hidden@example.test"
    message["Subject"] = "Склад"
    message["References"] = "<ancestor@test>"
    message["Message-ID"] = "<source@test>"
    message.set_content("Body of original")
    for filename in ["a.txt", "b.txt"]:
        message.add_attachment(b"contents", maintype="text", subtype="plain", filename=filename)
    monkeypatch.setattr(compose, "_original", AsyncMock(return_value=(message, "digest")))
    return message


@pytest.mark.asyncio
async def test_reply_all_excludes_self_and_duplicate_and_hides_bcc(original):
    fields = await compose.load_source(None, {"archive_id": 1}, "reply_all")
    assert fields["to"] == ["reply@example.test", "team@example.test"]
    assert fields["cc"] == ["copy@example.test"] and fields["bcc"] == []
    fields.update(bcc=["private@example.test"], body="Yes!", attachment_ids=[], mode="reply_all")
    raw, recipients = await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<draft@test>")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert "Bcc" not in msg and b"private@example.test" not in raw
    assert recipients == [*fields["to"], *fields["cc"], *fields["bcc"]]
    assert msg["In-Reply-To"] == "<source@test>"
    assert msg["References"] == "<ancestor@test> <source@test>"


@pytest.mark.asyncio
async def test_forward_changed_subject_and_removable_attachments(original):
    fields = await compose.load_source(None, {"archive_id": 1}, "forward")
    assert "Body of original" in fields["body"] and "hidden@example.test" not in fields["body"]
    fields.update(to=["to@example.test"], subject="New", attachment_ids=[1], mode="forward")
    raw, _ = await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<draft@test>")
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert [part.get_filename() for part in msg.iter_attachments()] == ["b.txt"]
    assert msg["In-Reply-To"] == "<source@test>" and msg["Subject"] == "New"
    fields["subject"] = "inject\r\nBcc: other@test"
    with pytest.raises(compose.ComposeError):
        await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<draft@test>")


@pytest.mark.asyncio
async def test_second_reply_contains_history_from_verified_parent_and_clean_formatting(original, monkeypatch):
    fields = await compose.load_source(None, {"archive_id": 1}, "reply")
    fields.update(body="First answer", body_html='<b>First answer</b><img src="https://tracking.invalid/">',
                  attachment_ids=[], mode="reply")
    raw, _ = await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<first@test>")
    parent = BytesParser(policy=policy.default).parsebytes(raw)
    monkeypatch.setattr(compose, "_original", AsyncMock(return_value=(parent, "digest")))
    fields.update(body="Second answer", body_html="<i>Second answer</i>", mode="reply_all")
    raw, _ = await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<second@test>")
    result = BytesParser(policy=policy.default).parsebytes(raw)
    plain = result.get_body(preferencelist=("plain",)).get_content()
    rich = result.get_body(preferencelist=("html",)).get_content()
    assert "> First answer" in plain and "> > Body of original" in plain
    assert "<i>Second answer</i>" in rich and "<b>First answer</b>" in rich and rich.count("<blockquote>") == 2
    assert "hidden@example.test" not in plain + rich and "tracking.invalid" not in rich
    assert "contents" not in plain + rich and not list(result.iter_attachments())
    assert result["In-Reply-To"] == "<first@test>" and "<source@test>" in result["References"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["new", "reply", "reply_all", "forward"])
async def test_editor_breaks_survive_delivery_and_sent_preview(original, mode):
    fields = await compose.load_source(None, {"archive_id": 1}, "reply")
    fields.update(
        mode=mode, attachment_ids=[],
        body="Один\nДва\n\nТри\n\n\nЧетыре\n\n-- \nПодпись",
        body_html="Один\r\n<b>Два\n\nТри</b>\n\n\nЧетыре<br><br>-- <br>Подпись",
    )
    raw, _ = await compose.prepare_outgoing(None, SimpleNamespace(**fields), "<lines@test>")
    mime = BytesParser(policy=policy.default).parsebytes(raw)
    plain = mime.get_body(preferencelist=("plain",)).get_content().replace("\r\n", "\n")
    assert plain.startswith(fields["body"] + "\n")
    sent = mime.get_body(preferencelist=("html",)).get_content()
    expected = "Один<br><b>Два<br><br>Три</b><br><br><br>Четыре<br><br>-- <br>Подпись"
    assert expected in sent
    assert expected in format_mail_html(sent).html
    assert ("<blockquote>" in sent) == (mode in {"reply", "reply_all"})


def test_html_delivery_keeps_blank_blocks_links_and_original_quote_separate(original):
    parent = EmailMessage()
    parent.set_content("<p>Quoted\nsource</p>", subtype="html")
    draft = SimpleNamespace(
        subject="Subject", mode="reply", source={}, to=["a@example.test"], cc=[], bcc=[], attachment_ids=[],
        body="A\n\nB\nC",
        body_html=('A<div><br></div><div><a href="https://example.test/a?x=1&amp;y=2">B&#10;C</a></div>'
                   '<a href="https://example.test/a\nb">broken</a>'),
    )
    mime, _, _ = compose._build_mime(draft, parent, "<lines@test>")
    sent = mime.get_body(preferencelist=("html",)).get_content()
    assert 'href="https://example.test/a?x=1&amp;y=2"' in sent
    assert "B<br>C</a>" in sent
    assert "https://example.test/a<br>" not in sent
    assert "A<div><br></div><div>" in format_mail_html(sent).html
    assert "<p>Quoted\nsource</p>" in sent.replace("\r\n", "\n")


@pytest.fixture
def smtp(monkeypatch):
    import aiosmtplib
    for field, value in {"smtp_host":"mail.example.test", "smtp_user":"login", "smtp_password":"synthetic",
                         "smtp_from_address":"me@example.test", "smtp_port":587}.items():
        monkeypatch.setattr(compose.settings, field, value)
    smtp = Mock(connect=AsyncMock(), login=AsyncMock(), mail=AsyncMock(), rcpt=AsyncMock(), data=AsyncMock())
    constructor = Mock(return_value=smtp)
    monkeypatch.setattr(aiosmtplib, "SMTP", constructor)
    return smtp, constructor


@pytest.mark.asyncio
async def test_required_cram_md5_uses_tls_and_never_falls_back_to_password_login(smtp, monkeypatch):
    server, ctor = smtp
    server.ehlo = AsyncMock()
    server.auth_crammd5 = AsyncMock(side_effect=RuntimeError("refused"))
    monkeypatch.setattr(compose.settings, "smtp_auth_method", "cram-md5")
    monkeypatch.setattr(compose.settings, "smtp_port", 465)
    with pytest.raises(compose.DeliveryRejected):
        await compose.deliver(b"synthetic", ["one@test"])
    assert ctor.call_args.kwargs["use_tls"] and ctor.call_args.kwargs["validate_certs"]
    server.auth_crammd5.assert_awaited_once()
    server.login.assert_not_awaited()
    server.data.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_recipient_rejection_does_not_send_data(smtp):
    server, ctor = smtp
    server.rcpt.side_effect = [None, RuntimeError("rejected")]
    with pytest.raises(compose.DeliveryRejected):
        await compose.deliver(b"synthetic", ["one@test","two@test"])
    assert ctor.call_args.kwargs["start_tls"] and ctor.call_args.kwargs["validate_certs"]
    server.data.assert_not_awaited()


@pytest.mark.asyncio
async def test_disconnected_after_data_is_ambiguous(smtp):
    server, _ = smtp
    server.data.side_effect = ConnectionError("lost confirmation")
    with pytest.raises(ConnectionError):
        await compose.deliver(b"synthetic", ["one@test"])
    server.data.assert_awaited_once()


@pytest.mark.asyncio
async def test_copy_journal_reconciles_without_second_append(monkeypatch):
    folder = MailboxFolder("Sent", "/", True, kind="sent")
    response = lambda lines: SimpleNamespace(result="OK", lines=lines)
    imap = SimpleNamespace(uid_search=AsyncMock(side_effect=[response([b"",b"OK"]),response([b"7",b"OK"])]),
                           append=AsyncMock(side_effect=ConnectionError("ack lost")))
    async def connected(coro):
        return await coro
    client = SimpleNamespace(client=imap, _while_connected=connected, list_reader_folders=AsyncMock(return_value=(False,[folder])),
                             examine_reader_folder=AsyncMock(), reader_identity_intact=True,
                             browse_folder_uid_headers=AsyncMock(return_value=[SimpleNamespace(uid=7,message_id="<draft@test>")]))
    @asynccontextmanager
    async def session():
        yield client
    monkeypatch.setattr(compose, "_imap", session)
    raw = b"Message-ID: <draft@test>\r\n\r\nbody"
    with pytest.raises(compose.CopyUnknown):
        await compose.store_sent(None, None, raw, allow_append=True)
    assert await compose.store_sent(None, None, raw, allow_append=False) == "Sent"
    imap.append.assert_awaited_once()

def test_forged_and_expired_live_sources_are_rejected(monkeypatch):
    from dataclasses import replace
    from src.api import workspace_reader as reader

    folder = MailboxFolder("Original", "/", True, wire_name=b"Original")
    card = reader.LiveCard(folder, 12, 45, False)
    first = compose.normalize_source({"read_binding": reader.issue_read_selector(card)})
    assert compose.source_key(first) == compose.source_key({"read_binding": reader.issue_read_selector(card)})
    assert compose.source_key(first) != compose.source_key({"read_binding": reader.issue_read_selector(replace(card, uid=46))})
    with pytest.raises(compose.ComposeError):
        compose.normalize_source({**first, "folder":"Sent"})
    token = reader.issue_read_selector(card)
    monkeypatch.setattr(reader.time, "time", lambda: 10**12)
    with pytest.raises(compose.ComposeError):
        compose.normalize_source({"read_binding": token})
    assert compose.normalize_source(first)["uid"] == 45


@pytest.mark.asyncio
async def test_saved_live_source_outlives_signing_key_and_reverifies_mime(monkeypatch, original):
    from src.api.workspace_reader import LiveCard, issue_read_selector

    monkeypatch.setattr(compose.settings, "secret_key", "a" * 40)
    digest = "f" * 64
    reader = AsyncMock(return_value=(original, digest))
    monkeypatch.setattr(compose, "_original", reader)
    card = LiveCard(MailboxFolder("Original", "/", True, wire_name=b"Original"), 12, 45, False)
    token = issue_read_selector(card)
    fields = await compose.load_source(None, {"read_binding": token}, "reply")
    draft = SimpleNamespace(**fields, mode="reply", attachment_ids=[])
    monkeypatch.setattr(compose.settings, "secret_key", "b" * 40)
    with pytest.raises(compose.ComposeError):
        compose.normalize_source({"read_binding": token})
    raw, recipients = await compose.prepare_outgoing(None, draft, "<durable@example.test>")
    assert b"<durable@example.test>" in raw and recipients
    reader.return_value = (original, "a" * 64)
    with pytest.raises(compose.ComposeError):
        await compose.prepare_outgoing(None, draft, "<changed@example.test>")
    reader.reset_mock()
    monkeypatch.setattr(compose.settings, "imap_user", "another-owner")
    with pytest.raises(compose.ComposeError):
        await compose.prepare_outgoing(None, draft, "<other@example.test>")
    reader.assert_not_awaited()


def test_rich_text_encodes_mail_content_without_active_markup():
    markup = compose._rich_body('**Bold** and *italic*\n- <img src=x>\n[label](https://example.test/a?x=1&y=2)')
    assert "<strong>Bold</strong>" in markup and "<em>italic</em>" in markup
    assert "<ul><li>&lt;img src=x&gt;</li></ul>" in markup and "&amp;y=2" in markup
    assert "<img" not in markup

@pytest.mark.asyncio
async def test_archive_source_rejects_changed_bytes_and_opens_without_smtp(tmp_path, monkeypatch):
    from hashlib import sha256

    monkeypatch.setattr(compose.settings, "smtp_user", "")
    monkeypatch.setattr(compose.settings, "smtp_password", "")
    monkeypatch.setattr(compose.settings, "smtp_from_address", "")
    monkeypatch.setattr(compose.settings, "mail_storage_path", str(tmp_path))
    raw = b"From: author@example.test\r\nTo: me@example.test\r\nSubject: report\r\n\r\nhello"
    digest = sha256(raw).hexdigest()
    path = tmp_path / digest[:2] / (digest + ".eml")
    path.parent.mkdir()
    path.write_bytes(raw)
    db = SimpleNamespace(scalar=AsyncMock(return_value=str(path)))
    for mode in ("reply", "reply_all", "forward"):
        fields = await compose.load_source(db, {"archive_id": 1}, mode)
        assert fields["source"]["sha256"] == digest
    path.write_bytes(raw + b"tampered")
    with pytest.raises(compose.ComposeError) as error:
        await compose.load_source(db, {"archive_id": 1}, "reply")
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_changed_imap_epoch_prevents_fetch(monkeypatch):
    from src.api.workspace_reader import LiveCard, issue_read_selector

    folder = MailboxFolder("Original", "/", True, wire_name=b"Original")
    binding = issue_read_selector(LiveCard(folder, 12, 45, False))
    client = SimpleNamespace(list_reader_folders=AsyncMock(return_value=(False,[folder])),
                             examine_reader_folder=AsyncMock(return_value=(13,100)),
                             _fetch_section_lines=AsyncMock())
    @asynccontextmanager
    async def session():
        yield client
    monkeypatch.setattr(compose, "_imap", session)
    with pytest.raises(compose.ComposeError) as error:
        await compose.load_source(None, {"read_binding": binding}, "reply")
    assert error.value.status_code == 409
    client._fetch_section_lines.assert_not_awaited()


def test_reply_to_on_owner_from_takes_precedence_over_original_recipients(monkeypatch):
    msg = EmailMessage()
    msg["From"] = "owner@example.org"
    msg["To"] = "alternate@example.org, group@example.org"
    msg["Reply-To"] = "desk@example.org"
    monkeypatch.setattr(compose.settings, "smtp_from_address", "owner@example.org")
    monkeypatch.setattr(compose.settings, "smtp_self_addresses", ["alternate@example.org"])
    assert compose._prefill(msg, "reply")["to"] == ["desk@example.org"]
    assert compose._prefill(msg, "reply_all")["to"] == ["desk@example.org", "group@example.org"]
