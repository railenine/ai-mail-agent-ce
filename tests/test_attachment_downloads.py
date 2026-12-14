from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from hashlib import sha256
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlencode

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import EmailMailbox
from src.db.models import Email
from src.mail import archive, archive_attachments
from src.mail.folders import MailboxFolder
from src.mail.folder_browse import BODY_LIMIT, parse_exact_reader_message
from src.main import app


BASE = "/api/workspace"
FILENAME = "report.bin"
NOW = datetime(2026, 11, 26, tzinfo=UTC)
LOCATION = {"folder": "INBOX", "uid_validity": 9, "uid": 7}
FOLDER_QUERY = {"path": "INBOX", "uid_validity": 9, "uids": "7"}


def attachment_url(email_id, part_id, original_sha256=None):
    path = f"{BASE}/archive/{email_id}/attachments/{part_id}"
    if original_sha256 is None:
        return path
    return f"{path}?{urlencode({'original_sha256': original_sha256})}"


def download_url(email_id, part_id, raw):
    return attachment_url(email_id, part_id, sha256(raw).hexdigest())


def original(*attachments):
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "sender@example.test"
    message["To"] = "recipient@example.test"
    message["Subject"] = "Synthetic original"
    message.set_content("Plain message body.")
    message.add_alternative("<p>HTML message body.</p>", subtype="html")
    for payload, filename, disposition in attachments:
        message.add_attachment(
            payload, maintype="application", subtype="octet-stream",
            filename=filename, disposition=disposition,
        )
    return message.as_bytes()


@pytest_asyncio.fixture
async def attachment_client(tmp_path, monkeypatch):
    storage = tmp_path / "archive"
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    monkeypatch.setattr(settings, "imap_enabled", False)
    monkeypatch.setattr(settings, "mail_sync_on_start", False)
    monkeypatch.setattr(settings, "mail_storage_path", str(storage))
    # save_original otherwise requires at least 2 GiB of free disk space.
    monkeypatch.setattr(
        archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=3 * 1024**3)),
    )

    @asynccontextmanager
    async def no_live_imap():
        pytest.fail("Attachment tests must not connect to IMAP")
        yield

    monkeypatch.setattr(workspace, "imap_session", no_live_imap)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    message_numbers = count(1)
    legacy_path = storage / "attachments" / "None" / FILENAME
    legacy_path.parent.mkdir(parents=True)
    legacy_path.write_bytes(b"stale extracted bytes")

    async def database():
        async with sessions() as session:
            yield session

    async def insert(raw=None, *, damage=None, archived=False, location=None, indexed=False, body_html=None, email_id=None):
        path = None
        if raw is not None:
            # A sibling with the same path prefix is still outside the configured root.
            root = tmp_path / "archive-outside" if damage == "outside" else storage
            saved_path, _ = archive.save_original(root, raw)
            path = Path(saved_path)
            if damage == "corrupt":
                path.write_bytes(original((b"wrong bytes", FILENAME, "attachment")))
            elif damage == "missing":
                path.unlink()
            elif damage == "noncanonical":
                path = path.rename(path.parent.parent / path.name)
        async with sessions() as session:
            record = Email(
                id=email_id,
                message_id=f"<{next(message_numbers)}@example.test>",
                sender="sender@example.test", subject="Synthetic", received_at=NOW,
                body_text="Plain message body.", body_html=body_html, is_archived=archived,
                raw_archive_path=str(path) if path else None,
                attachments_metadata=[{"filename": FILENAME, "path": str(legacy_path)}],
            )
            session.add(record)
            await session.flush()
            if indexed:
                message = BytesParser(policy=policy.default).parsebytes(raw)
                record.attachments_metadata = archive.save_attachment_index(message, raw, storage, record.id)
            if location is not None:
                session.add(EmailMailbox(email_id=record.id, last_seen_at=NOW, **location))
            await session.commit()
            return record.id

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            yield client, insert, sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_download_resolves_attachment_ordinal_within_requested_original(attachment_client):
    client, insert, _ = attachment_client
    first_raw = original(
        (b"first\x00report", FILENAME, "attachment"),
        (b"second\xffreport", FILENAME, "inline"),  # A filename is sufficient.
        (b"unnamed attachment", None, "attachment"),  # So is the disposition.
    )
    second_raw = original((b"third report", FILENAME, "attachment"))
    first = await insert(first_raw)
    second = await insert(second_raw)

    for email_id, part_id, raw, expected in [
        (first, 0, first_raw, b"first\x00report"),
        (first, 1, first_raw, b"second\xffreport"),
        (first, 2, first_raw, b"unnamed attachment"),
        (second, 0, second_raw, b"third report"),
    ]:
        response = await client.get(download_url(email_id, part_id, raw))
        assert response.status_code == 200
        assert response.content == expected
    assert (await client.get(download_url(first, 3, first_raw))).status_code == 404
    assert (await client.get(download_url(second, 1, second_raw))).status_code == 404
    assert (await client.get(download_url(max(first, second) + 1, 0, first_raw))).status_code == 404


@pytest.mark.asyncio
async def test_download_requires_a_matching_lowercase_sha256(attachment_client, monkeypatch):
    client, insert, _ = attachment_client
    raw = original((b"original bytes", FILENAME, "attachment"))
    email_id = await insert(raw)
    digest = sha256(raw).hexdigest()
    assert (await client.get(attachment_url(email_id, 0, digest))).status_code == 200

    # A mismatched digest is 404 even if the current original breaches download limits.
    monkeypatch.setattr(archive_attachments, "MAX_ORIGINAL_BYTES", 1)
    for invalid in (None, "", digest.upper(), digest[:-1], f"{digest}\n", "g" * 64, "0" * 64, "../mail.eml"):
        response = await client.get(attachment_url(email_id, 0, invalid))
        assert response.status_code == 404
        assert "content-disposition" not in response.headers


@pytest.mark.asyncio
async def test_stale_download_url_cannot_fetch_reused_sqlite_id(attachment_client):
    client, insert, sessions = attachment_client
    prior_raw = original((b"prior attachment", FILENAME, "attachment"))
    prior_id = await insert(prior_raw, indexed=True)
    [prior_detail] = (await client.get(f"{BASE}/threads/email-{prior_id}")).json()
    [prior_part] = prior_detail["attachment_downloads"]
    prior_url = attachment_url(prior_id, prior_part["part_id"], prior_part["original_sha256"])
    assert (await client.get(prior_url)).content == b"prior attachment"

    async with sessions() as session:
        await session.delete(await session.get(Email, prior_id))
        await session.commit()

    new_raw = original((b"replacement attachment", FILENAME, "attachment"))
    # Simulate an explicit ID reuse (e.g. a legacy import). New SQLite
    # databases now allocate monotonically increasing IDs even after purge.
    new_id = await insert(new_raw, indexed=True, email_id=prior_id)
    assert new_id == prior_id
    [new_detail] = (await client.get(f"{BASE}/threads/email-{new_id}")).json()
    [new_part] = new_detail["attachment_downloads"]
    assert new_part["original_sha256"] == sha256(new_raw).hexdigest()

    assert (await client.get(prior_url)).status_code == 404
    response = await client.get(attachment_url(new_id, new_part["part_id"], new_part["original_sha256"]))
    assert response.status_code == 200
    assert response.content == b"replacement attachment"


@pytest.mark.asyncio
async def test_stale_attachment_index_cannot_label_or_bind_a_different_original(attachment_client):
    client, insert, sessions = attachment_client
    raw_a = original((b"prior attachment", FILENAME, "attachment"))
    email_id = await insert(raw_a, indexed=True)
    raw_b = original((b"current attachment", "current.bin", "attachment"))
    path_b, _ = archive.save_original(Path(settings.mail_storage_path), raw_b)
    async with sessions() as session:
        row = await session.get(Email, email_id)
        assert row.attachments_metadata[0]["filename"] == FILENAME
        row.raw_archive_path = path_b
        await session.commit()

    [detail] = (await client.get(f"{BASE}/threads/email-{email_id}")).json()
    assert detail["attachments"] == ["current.bin"]
    assert detail["attachment_downloads"] == [{
        "part_id": 0, "filename": "current.bin", "original_sha256": sha256(raw_b).hexdigest(),
    }]
    assert (await client.get(download_url(email_id, 0, raw_a))).status_code == 404
    assert (await client.get(download_url(email_id, 0, raw_b))).content == b"current attachment"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["corrupt", "missing", "outside", "noncanonical", "unarchived"])
async def test_unavailable_original_cannot_use_historical_extracted_bytes(attachment_client, damage):
    client, insert, _ = attachment_client
    raw = None if damage == "unarchived" else original((b"canonical bytes", FILENAME, "attachment"))
    email_id = await insert(raw, damage=damage)

    url = download_url(email_id, 0, raw) if raw is not None else attachment_url(email_id, 0, "0" * 64)
    response = await client.get(url)
    assert response.status_code == 404
    assert b"stale extracted bytes" not in response.content


@pytest.mark.asyncio
async def test_unverified_original_has_no_download_descriptor_even_with_index(attachment_client):
    client, insert, _ = attachment_client
    raw = original((b"original bytes", FILENAME, "attachment"))
    email_id = await insert(raw, indexed=True, damage="corrupt")

    [detail] = (await client.get(f"{BASE}/threads/email-{email_id}")).json()
    assert detail["attachments"] == [FILENAME]
    assert not detail["attachment_downloads"]
    assert (await client.get(download_url(email_id, 0, raw))).status_code == 404


@pytest.mark.asyncio
async def test_message_body_is_not_a_downloadable_attachment(attachment_client):
    client, insert, _ = attachment_client
    raw = original()
    email_id = await insert(raw)

    assert (await client.get(download_url(email_id, 0, raw))).status_code == 404


@pytest.mark.asyncio
async def test_inline_resource_and_nested_message_keep_slots_but_are_not_downloadable(
    attachment_client,
):
    client, insert, _ = attachment_client
    message = EmailMessage(policy=policy.SMTP)
    message.set_content("Outer body.")
    message.add_attachment(
        b"CID resource", maintype="image", subtype="png", filename="inline.png",
        disposition="inline", cid="<preview@example.test>",
    )
    nested = EmailMessage(policy=policy.SMTP)
    nested.set_content("Forwarded body.")
    nested.add_attachment(b"nested bytes", maintype="application", subtype="octet-stream",
                          filename="nested.bin")
    message.add_attachment(nested, filename="forwarded.eml")
    message.add_attachment(b"outer bytes", maintype="application", subtype="octet-stream",
                           filename="outer.bin")
    raw = message.as_bytes()
    email_id = await insert(raw)

    for excluded_slot in (0, 1, 2):
        assert (await client.get(download_url(email_id, excluded_slot, raw))).status_code == 404
    response = await client.get(download_url(email_id, 3, raw))
    assert response.status_code == 200
    assert response.content == b"outer bytes"

    response = await client.get(f"{BASE}/threads/email-{email_id}")
    assert response.status_code == 200
    [detail] = response.json()
    assert [
        (item["part_id"], item["filename"]) for item in detail["attachment_downloads"]
    ] == [(3, "outer.bin")]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit_name", ["MAX_ORIGINAL_BYTES", "MAX_ATTACHMENT_BYTES"])
async def test_download_rejects_raw_or_decoded_size_over_limit(attachment_client, monkeypatch, limit_name):
    client, insert, _ = attachment_client
    payload = b"binary attachment\x00\xff"
    raw = original((payload, FILENAME, "attachment"))
    email_id = await insert(raw)
    url = download_url(email_id, 0, raw)
    exact_size = len(raw) if limit_name == "MAX_ORIGINAL_BYTES" else len(payload)

    monkeypatch.setattr(archive_attachments, limit_name, exact_size)
    response = await client.get(url)
    assert response.status_code == 200
    assert response.content == payload

    monkeypatch.setattr(archive_attachments, limit_name, exact_size - 1)
    assert (await client.get(url)).status_code == 413


@pytest.mark.asyncio
async def test_zero_byte_attachment_is_a_successful_empty_download(attachment_client):
    client, insert, _ = attachment_client
    raw = original((b"", "empty.bin", "attachment"))
    email_id = await insert(raw)

    response = await client.get(download_url(email_id, 0, raw))
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-disposition"].startswith("attachment;")


@pytest.mark.asyncio
async def test_invalid_base64_does_not_return_a_partial_download(attachment_client):
    client, insert, _ = attachment_client
    prefix = b"partial bytes"
    complete = b"partial bytes and the remainder"
    encoded = b64encode(complete)
    raw = original((complete, FILENAME, "attachment"))
    assert encoded in raw
    # The permissive stdlib decoder yields the prefix from this malformed payload.
    raw = raw.replace(encoded, b64encode(prefix) + b"!!!", 1)
    email_id = await insert(raw)

    response = await client.get(download_url(email_id, 0, raw))
    assert response.status_code == 404
    assert prefix not in response.content


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [False, True], ids=["historical", "indexed"])
async def test_decoded_oversize_attachment_has_no_download_descriptor(attachment_client, monkeypatch, indexed):
    client, insert, _ = attachment_client
    monkeypatch.setattr(archive_attachments, "MAX_ATTACHMENT_BYTES", 4)
    raw = original((b"12345", "oversize.bin", "attachment"), (b"1234", "allowed.bin", "attachment"))
    email_id = await insert(raw, indexed=indexed)

    response = await client.get(f"{BASE}/threads/email-{email_id}")
    assert response.status_code == 200
    [detail] = response.json()
    assert detail["attachments"] == ["oversize.bin", "allowed.bin"]
    assert [
        (item["part_id"], item["filename"]) for item in detail["attachment_downloads"]
    ] == [(1, "allowed.bin")]
    assert (await client.get(download_url(email_id, 0, raw))).status_code == 413


@pytest.mark.asyncio
async def test_archived_cid_preview_survives_raw_download_limit(attachment_client, monkeypatch):
    client, insert, _ = attachment_client
    html = '<p>Logo</p><img src="cid:logo@example.test">'
    message = EmailMessage(policy=policy.SMTP)
    message.set_content(html, subtype="html")
    png = b"\x89PNG\r\n\x1a\n"
    message.add_related(png, maintype="image", subtype="png", cid="<logo@example.test>")
    message.add_attachment(b"download", maintype="application", subtype="octet-stream",
                           filename=FILENAME)
    raw = message.as_bytes()
    monkeypatch.setattr(archive_attachments, "MAX_ORIGINAL_BYTES", len(raw) - 1)
    email_id = await insert(raw, location=LOCATION, body_html=html)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)

    response = await client.get(f"{BASE}/folders/messages", params=FOLDER_QUERY)
    assert response.status_code == 200
    [detail] = response.json()["messages"]
    assert detail["archive_id"] == email_id
    assert not detail.get("attachment_downloads")
    formatted = detail["formatted"]
    assert formatted["html"].strip() == "<p>Logo</p>"
    assert formatted["html_with_media"] is not None
    assert f'data:image/png;base64,{b64encode(png).decode("ascii")}' in formatted["html_with_media"]
    assert (await client.get(download_url(email_id, 0, raw))).status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "epoch", "prefix", "size", "corrupt", "missing"])
async def test_live_cid_uses_only_the_matching_verified_archive_original(attachment_client, monkeypatch, mismatch):
    _, insert, sessions = attachment_client
    html = '<p>Live text</p><img alt="Diagram" src="cid:diagram">'
    message = EmailMessage(policy=policy.SMTP)
    message.set_content(html, subtype="html")
    png = b"\x89PNG\r\n\x1a\n" + bytes(BODY_LIMIT)
    message.add_related(png, maintype="image", subtype="png", cid="<diagram>")
    raw = message.as_bytes()
    location = dict(LOCATION, uid_validity=8) if mismatch == "epoch" else LOCATION
    archived = raw.replace(b"Live text", b"Else text") if mismatch == "prefix" else raw
    await insert(archived, location=location, body_html="<p>Different cached body</p>", damage=mismatch)
    size = len(raw) + (mismatch == "size")
    lines = [f"1 FETCH (UID 7 RFC822.SIZE {size} BODY[]<0> {{{BODY_LIMIT}}}".encode(),
             raw[:BODY_LIMIT], b")"]
    card = parse_exact_reader_message(lines, 7)
    assert card["truncated"] and "src=" not in card["formatted"].html_with_media
    card.update(observed_location=LOCATION, mailbox_locations=[LOCATION])
    async with sessions() as db:
        await workspace._finish_live_messages(db, [card], [], None, identity_unavailable=False)
    assert "Live text" in card["formatted"].html and "Different cached body" not in card["formatted"].html
    assert "_live_cid_html" not in card
    if mismatch:
        assert "src=" not in card["formatted"].html_with_media
    else:
        assert b64encode(png).decode() in card["formatted"].html_with_media
    assert not card.get("archive_id") and not card.get("attachment_downloads")


@pytest.mark.asyncio
async def test_selected_original_gets_first_image_budget_without_reordering_the_thread(attachment_client, monkeypatch):
    _, insert, sessions = attachment_client
    html = '<img src="cid:image" alt="Photo">'
    message = EmailMessage(policy=policy.SMTP)
    message.set_content(html, subtype="html")
    png = b"\x89PNG\r\n\x1a\n"
    message.add_related(png, maintype="image", subtype="png", cid="<image>")
    keys = [await insert(message.as_bytes(), indexed=True, body_html=html) for _ in range(3)]
    locations = {key: SimpleNamespace(uid=key, folder="INBOX", is_read=True, read_sync_pending=False)
                 for key in keys}
    small_budget = workspace.ImageBudget(2 * len(png))
    monkeypatch.setattr(workspace, "ImageBudget", lambda: small_budget)
    async with sessions() as db:
        rows = await workspace.archived_messages(db, locations, aliases={}, chronological=True, selected=keys[0])
    assert [row["archive_id"] for row in rows] == keys
    assert ["src=" in row["formatted"].html_with_media for row in rows] == [True, False, True]


@pytest.mark.asyncio
async def test_old_local_thread_without_attachment_index_recovers_cid(attachment_client):
    client, insert, _ = attachment_client
    html = '<p>Old letter</p><img src="cid:diagram">'
    message = EmailMessage(policy=policy.SMTP)
    message.set_content(html, subtype="html")
    png = b"\x89PNG\r\n\x1a\n" + bytes(85000)
    message.add_related(png, maintype="image", subtype="png", cid="<diagram>")
    email_id = await insert(message.as_bytes(), indexed=True, body_html=html)
    response = await client.get(f"{BASE}/threads/email-{email_id}")
    assert response.status_code == 200
    [detail] = response.json()
    assert b64encode(png).decode() in detail["formatted"]["html_with_media"]
    assert "data:image" not in detail["formatted"]["html"]
    assert not detail["attachments"] and not detail["has_attachments"]


@pytest.mark.asyncio
async def test_download_forces_safe_headers_even_for_an_html_attachment(attachment_client):
    client, insert, _ = attachment_client
    payload = b"<p>Attachment, not a page.</p>"
    raw = original((payload, FILENAME, "attachment"))
    raw = raw.replace(b"Content-Type: application/octet-stream", b"Content-Type: text/html")
    # RFC 2231 is needed here: header assignment rejects literal CR and LF.
    raw = raw.replace(
        b"filename=\"report.bin\"",
        b"filename*=utf-8''%D0%BE%D1%82%D1%87%D1%91%D1%82%00%0D%0A.html",
    )
    [mime_part] = BytesParser(policy=policy.default).parsebytes(raw).iter_attachments()
    assert mime_part.get_filename() == "отчёт\x00\r\n.html"
    email_id = await insert(raw)

    response = await client.get(download_url(email_id, 0, raw))
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"].lower() == "nosniff"
    assert "no-store" in {
        directive.strip().lower() for directive in response.headers["cache-control"].split(",")
    }
    disposition = response.headers["content-disposition"]
    assert disposition.split(";", 1)[0].lower() == "attachment"
    assert disposition.isascii()
    decoded = unquote(disposition)
    assert "отчёт" in decoded
    assert all(ord(char) >= 32 and ord(char) != 127 for char in decoded)


def assert_download_descriptors(detail, raw):
    descriptors = detail["attachment_downloads"]
    digest = sha256(raw).hexdigest()
    assert descriptors == [
        {"part_id": 0, "filename": FILENAME, "original_sha256": digest},
        {"part_id": 1, "filename": FILENAME, "original_sha256": digest},
    ]


@pytest.mark.asyncio
async def test_thread_details_offer_verified_downloads_but_not_legacy_paths(attachment_client):
    client, insert, _ = attachment_client
    raw = original((b"first", FILENAME, "attachment"), (b"second", FILENAME, "attachment"))
    for archived in (False, True):
        email_id = await insert(raw, archived=archived)
        response = await client.get(f"{BASE}/threads/email-{email_id}", params={"archived": archived})
        assert response.status_code == 200
        [detail] = response.json()
        assert_download_descriptors(detail, raw)

    email_id = await insert()
    response = await client.get(f"{BASE}/threads/email-{email_id}")
    assert response.status_code == 200
    [detail] = response.json()
    assert not detail.get("attachment_downloads")


@pytest.mark.asyncio
async def test_folder_detail_offers_downloads_only_for_archived_representation(
    attachment_client, monkeypatch,
):
    client, insert, _ = attachment_client
    raw = original((b"first", FILENAME, "attachment"), (b"second", FILENAME, "attachment"))
    email_id = await insert(raw, location=LOCATION)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)

    response = await client.get(f"{BASE}/folders/messages", params=FOLDER_QUERY)
    assert response.status_code == 200
    [detail] = response.json()["messages"]
    assert detail["archive_id"] == email_id
    assert_download_descriptors(detail, raw)

    class FakeIMAP:
        async def list_folders(self):
            return [MailboxFolder("INBOX", "/", True)]

        async def examine_folder(self, folder):
            return 9, 1

    @asynccontextmanager
    async def live_session():
        yield FakeIMAP()

    async def load_thread(*args, **kwargs):
        return [{
            "uid": 7, "folder": "INBOX", "body_text": "Live body.", "sender": "sender@example.test",
            "received_at": None, "sent_at": None, "formatted": None, "unread": False,
            "truncated": False, "attachments": [FILENAME], "mailbox_locations": [LOCATION],
        }], False

    monkeypatch.setattr(settings, "mail_sync_on_start", False)
    monkeypatch.setattr(workspace, "imap_session", live_session)
    monkeypatch.setattr(workspace, "load_thread", load_thread)
    response = await client.get(f"{BASE}/folders/messages", params=FOLDER_QUERY)
    assert response.status_code == 200
    [detail] = response.json()["messages"]
    assert detail["image_email_id"] == email_id  # A live alias is not an archive representation.
    assert detail["attachments"] == [FILENAME]
    assert not detail.get("attachment_downloads")
