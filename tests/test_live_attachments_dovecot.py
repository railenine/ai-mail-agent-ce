"""Opt-in TLS integration: TEST_LIVE_ATTACHMENTS_DOVECOT=1 with the local Dovecot image."""

import asyncio
import imaplib
import os
import re
import secrets
import ssl
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from test_live_attachments import DOCX_TYPE, office_document

MIB = 1024 * 1024
API = "/api/workspace/folders"


@asynccontextmanager
async def disposable_dovecot(tmp_path):
    """Use the same TLS/tmpfs setup as the opt-in thread MOVE integration."""
    name = "test-live-attachments-" + secrets.token_hex(8)
    password = secrets.token_hex(20)

    def docker(*args, check=True):
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=check, timeout=20,
        )

    with TemporaryDirectory(dir=tmp_path) as temp:
        config = Path(temp) / "dovecot.conf"
        cert = Path(temp) / "test-cert.pem"
        config.write_text(f"""
protocols = imap
listen = *
ssl = required
ssl_cert = </tmp/test-cert.pem
ssl_key = </tmp/test-key.pem
mail_home = /srv/mail/%u
mail_location = maildir:~/Mail
first_valid_uid = 1000
last_valid_uid = 1000
passdb {{
  driver = static
  args = password={password}
}}
userdb {{
  driver = static
  args = uid=1000 gid=1000 home=/srv/mail/%u
}}
log_path = /dev/stderr
""", encoding="ascii")

        try:
            docker(
                "run", "-d", "--pull=never", "--name", name, "-p", "127.0.0.1::993",
                "--tmpfs", "/srv/mail:rw,uid=1000,gid=1000,mode=0700",
                "--mount", f"type=bind,source={config},target=/test.conf,readonly",
                "--entrypoint", "sh", "dovecot/dovecot:2.3.21.1", "-ec",
                "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost "
                "-addext subjectAltName=DNS:localhost,IP:127.0.0.1 -keyout /tmp/test-key.pem "
                "-out /tmp/test-cert.pem 2>/dev/null; exec dovecot -F -c /test.conf",
            )
            address = docker("port", name, "993/tcp").stdout.strip()
            assert address.startswith("127.0.0.1:")
            port = int(address.rsplit(":", 1)[1])
            async with asyncio.timeout(15):
                while True:
                    if docker("cp", f"{name}:/tmp/test-cert.pem", str(cert), check=False).returncode == 0:
                        context = ssl.create_default_context(cafile=str(cert))
                        try:
                            with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=1, ssl_context=context):
                                break
                        except (ConnectionError, TimeoutError):
                            pass
                    await asyncio.sleep(0.2)
            yield port, password, cert, context
        finally:
            docker("rm", "-f", name, check=False)


def inbox_snapshot(connection):
    assert connection.select("INBOX", readonly=True) == ("OK", [b"1"])
    epoch = int(connection.response("UIDVALIDITY")[1][0])
    status, found = connection.uid("SEARCH", None, "ALL")
    assert status == "OK"
    uid, = found[0].split()
    status, metadata = connection.uid("FETCH", uid, "(UID FLAGS RFC822.SIZE)")
    assert status == "OK"
    row, = metadata
    assert b"\\Seen" not in imaplib.ParseFlags(row)
    size = int(re.search(rb"\bRFC822\.SIZE (\d+)", row)[1])
    assert connection.select("Filed", readonly=True) == ("OK", [b"0"])
    return epoch, int(uid), size


def assert_no_full_original_fetch(fetches, size):
    ranges = []
    for command in fetches:
        assert not re.search(r"\bRFC822(?:\.TEXT)?(?=[ )])", command)
        assert not re.search(r"\bBODY(?:\.PEEK)?\[TEXT\](?!<)", command)
        for section in re.finditer(r"\b(?:BODY|BINARY)(?:\.PEEK)?\[\](?:<(\d+)\.(\d+)>)?", command):
            assert section[1] is not None, command
            start, count = map(int, section.groups())
            assert count < size, command
            ranges.append((start, start + count))

    # Also catch a complete original assembled via multiple partial FETCHes.
    covered = 0
    for start, end in sorted(ranges):
        if start > covered:
            break
        covered = max(covered, end)
    assert covered < size


def fetched_attachment_sections(fetches):
    return {
        section
        for command in fetches
        for section in re.findall(r"\b(?:BODY|BINARY)(?:\.PEEK)?\[(\d+(?:\.\d+)*)\]", command)
    }


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("TEST_LIVE_ATTACHMENTS_DOVECOT") != "1",
    reason="requires the local Dovecot Docker image",
)
async def test_large_live_attachments_on_disposable_dovecot(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from src.config import settings
    from src.db import get_db, get_engine, init_db
    from src.mail.imap_client import _FolderProtocol
    from src.mail import live_attachments
    from src.main import app

    large = bytes(range(256)) * (26 * MIB // 256)
    docx = office_document("docx")
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = "sender@example.test"
    message["To"] = "receiver@example.test"
    message["Subject"] = "Large synthetic document delivery"
    message["Message-ID"] = "<large-live-attachments@example.test>"
    message["Date"] = datetime(2026, 11, 27, 10, 30, tzinfo=timezone.utc)
    message.set_content("The document is in the last MIME part.")
    message.add_attachment(large, maintype="application", subtype="octet-stream", filename="large.bin")
    main, subtype = DOCX_TYPE.split("/")
    message.add_attachment(docx, maintype=main, subtype=subtype, filename="late.docx")
    wire = message.as_bytes()
    del message
    assert wire.index(b'filename="late.docx"') > 32 * MIB

    async with disposable_dovecot(tmp_path) as (port, password, cert, context):
        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=30, ssl_context=context) as connection:
            assert connection.login("synthetic", password)[0] == "OK"
            assert connection.create("Filed")[0] == "OK"
            assert connection.append("INBOX", None, None, wire)[0] == "OK"
            before = inbox_snapshot(connection)
        epoch, uid, size = before
        assert size == len(wire)
        del wire

        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        for key, value in {
            "imap_enabled": True, "imap_move_enabled": False, "mail_sync_on_start": False,
            "imap_host": "127.0.0.1", "imap_port": port,
            "imap_user": "synthetic", "imap_password": password,
        }.items():
            monkeypatch.setattr(settings, key, value)

        # Observe real commands without replacing the connection or reply parser.
        fetches = []
        send = _FolderProtocol.send

        def record_fetch(self, line, scrub=None):
            if re.match(r"^\S+\s+(?:UID\s+)?FETCH\s", line, re.I):
                fetches.append(line.upper())
            return send(self, line, scrub)

        monkeypatch.setattr(_FolderProtocol, "send", record_fetch)
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine)

        async def test_db():
            async with sessions() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, test_db)
        try:
            await init_db(engine)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            ) as http:
                detail = await http.get(f"{API}/messages", params={
                    "path": "INBOX", "uid_validity": epoch, "uids": str(uid), "live_only": True,
                })
                assert detail.status_code == 200, detail.text
                card, = detail.json()["messages"]
                assert card["truncated"] and not card["live_attachments"]
                assert card["manifest_binding"], "large live card has no explicit manifest action"
                manifest = await http.get(f"{API}/attachments/manifest/{card['manifest_binding']}")
                assert manifest.status_code == 200, manifest.text
                assert not fetched_attachment_sections(fetches)
                manifest_data = manifest.json()
                assert manifest_data["attachments"] == ["large.bin", "late.docx"]
                rows = manifest_data["live_attachments"]
                assert [row["filename"] for row in rows] == ["large.bin", "late.docx"]
                # Advance only the capability issuer/verifier clock. TLS, IMAP and
                # the HTTP client still run normally against the disposable mailbox.
                later = live_attachments.time.time() + 301
                monkeypatch.setattr(live_attachments, "time", SimpleNamespace(time=lambda: later))
                mark = len(fetches)
                expired = await http.get(f"{API}/attachments/{rows[-1]['binding']}")
                assert expired.status_code == 404 and len(fetches) == mark
                fresh = await http.get(f"{API}/attachments/refresh", params={
                    "path": "INBOX", "uid_validity": epoch, "uid": uid,
                })
                assert fresh.status_code == 200
                renewed = fresh.json()
                assert renewed["attachment_context"] == card["attachment_context"]
                assert renewed["manifest_binding"] != card["manifest_binding"]
                assert not fetched_attachment_sections(fetches[mark:])
                new_manifest = await http.get(f"{API}/attachments/manifest/{renewed['manifest_binding']}")
                assert new_manifest.status_code == 200
                new_rows = new_manifest.json()["live_attachments"]
                assert [(r["part_id"], r["section_version"]) for r in new_rows] == [
                    (r["part_id"], r["section_version"]) for r in rows
                ]
                for row, payload, media, section in zip(
                    new_rows, (large, docx), ("application/octet-stream", DOCX_TYPE), ("2", "3"), strict=True,
                ):
                    mark = len(fetches)
                    download = await http.get(f"{API}/attachments/{row['binding']}")
                    assert download.status_code == 200
                    assert download.headers["content-type"] == media
                    assert download.headers["content-disposition"].startswith("attachment;")
                    assert len(download.content) == len(payload)
                    assert sha256(download.content).digest() == sha256(payload).digest()
                    assert fetched_attachment_sections(fetches[mark:]) == {section}
        finally:
            await engine.dispose()

        assert fetches, "no outgoing FETCH was observed"
        assert_no_full_original_fetch(fetches, size)
        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=5, ssl_context=context) as connection:
            assert connection.login("synthetic", password)[0] == "OK"
            assert inbox_snapshot(connection) == before
