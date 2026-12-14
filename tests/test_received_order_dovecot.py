"""Opt-in TLS integration: TEST_RECEIVED_ORDER_DOVECOT=1 uses disposable Dovecot."""

import imaplib
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from test_live_attachments_dovecot import disposable_dovecot


def persistent_flags(connection):
    status, rows = connection.uid("FETCH", "1:*", "(UID FLAGS)")
    assert status == "OK"
    # \Recent is session-specific; compare all permanent flags by physical UID.
    return {
        int(re.search(rb"\bUID (\d+)", row)[1]): set(imaplib.ParseFlags(row)) - {b"\\Recent"}
        for row in rows
    }


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("TEST_RECEIVED_ORDER_DOVECOT") != "1",
    reason="requires the local Dovecot Docker image",
)
async def test_received_order_across_move_and_page_boundary(tmp_path, monkeypatch):
    from src.mail.imap_client import IMAPClient, _FolderProtocol

    start = datetime(2025, 1, 1, 12, tzinfo=timezone.utc)
    async with disposable_dovecot(tmp_path) as (port, password, cert, context):
        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=10, ssl_context=context) as seed:
            assert seed.login("synthetic", password)[0] == "OK"
            assert seed.create("Filed")[0] == "OK"
            for day in range(52):
                # Sender dates run backwards; filing day 1 last gives it the highest UID.
                wire = (
                    f"From: sender@example.test\r\nSubject: Receipt {day}\r\n"
                    f"Message-ID: <receipt-{day}@example.test>\r\n"
                    f"Date: {format_datetime(start - timedelta(days=day))}\r\n\r\nSynthetic.\r\n"
                ).encode("ascii")
                folder = "INBOX" if day == 1 else "Filed"
                flags = r"(\Seen \Flagged)" if day % 3 == 0 else None
                assert seed.append(folder, flags, start + timedelta(days=day), wire)[0] == "OK"
            assert seed.select("INBOX") == ("OK", [b"1"])
            status, [uid] = seed.uid("SEARCH", None, "ALL")
            assert status == "OK"
            assert seed.uid("MOVE", uid, "Filed")[0] == "OK"
            assert seed.select("Filed", readonly=True) == ("OK", [b"52"])
            before = persistent_flags(seed)
            assert len(before) == 52

            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            commands = []
            send = _FolderProtocol.send

            def record_sort(self, line, scrub=None):
                if re.match(r"^\S+\s+UID SORT\s", line, re.I):
                    commands.append(line.upper())
                return send(self, line, scrub)

            monkeypatch.setattr(_FolderProtocol, "send", record_sort)
            client = IMAPClient("127.0.0.1", port, "synthetic", password)
            try:
                await client.connect(select_mailbox=False)
                filed = next(folder for folder in await client.list_folders() if folder.path == "Filed")
                _, total = await client.examine_folder(filed)
                assert total == 52
                first = await client.browse_received_headers(total, 0)
                second = await client.browse_received_headers(total, 50)
                assert not await client.browse_received_headers(total, total)
            finally:
                await client.disconnect()

            assert any(re.search(r"\bARRIVAL\b", command) for command in commands)
            assert [row.subject for row in first] == [f"Receipt {day}" for day in range(51, 1, -1)]
            assert [row.subject for row in second] == ["Receipt 1", "Receipt 0"]
            assert second[0].uid == max(before)
            for day, row in zip(range(51, -1, -1), first + second, strict=True):
                assert row.received_at == start + timedelta(days=day)
            assert persistent_flags(seed) == before
