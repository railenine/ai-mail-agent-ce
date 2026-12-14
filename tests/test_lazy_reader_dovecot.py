"""Opt-in TLS integration: TEST_LAZY_READER_DOVECOT=1 uses disposable Dovecot."""

import imaplib
import os
import re
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from test_live_attachments_dovecot import disposable_dovecot
from test_received_order_dovecot import persistent_flags

API = "/api/workspace/folders"
_FETCH = re.compile(r"^\S+\s+(UID\s+)?FETCH\s+(\S+)\s+(.*)$", re.I)
_SECTION = re.compile(
    r"\b(?:BODY|BINARY)(?:\.PEEK)?\[([^\]]*)\](?:<\d+\.\d+>)?"
    r"|\bRFC822(?:\.TEXT)?(?=[ )]|$)",
    re.I,
)


def _body_reads(fetches):
    return [
        (folder, bool(uid_mode), sequence, item[0])
        for folder, (uid_mode, sequence, fields) in fetches
        for item in _SECTION.finditer(fields)
        if not (item[1] or "").upper().startswith("HEADER")
    ]


def _snapshot(connection):
    mailboxes = {}
    for folder in ("INBOX", "Filed"):
        assert connection.select(folder, readonly=True)[0] == "OK"
        epoch = int(connection.response("UIDVALIDITY")[1][0])
        mailboxes[folder] = (epoch, persistent_flags(connection))
    return mailboxes


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("TEST_LAZY_READER_DOVECOT") != "1",
    reason="requires the local Dovecot Docker image",
)
async def test_lazy_reader_fetches_only_the_expanded_live_message(tmp_path, monkeypatch):
    from src.config import settings
    from src.db import get_db, get_engine, init_db
    from src.mail.imap_client import _FolderProtocol
    from src.main import app

    def message(key, subject, day, refs=()):
        mail = EmailMessage(policy=policy.SMTP)
        mail["From"] = "sender@example.test"
        mail["To"] = "reader@example.test"
        mail["Subject"] = subject
        mail["Message-ID"] = f"<{key}@example.test>"
        mail["Date"] = sent + timedelta(days=day)
        if refs:
            ids = [f"<{ref}@example.test>" for ref in refs]
            mail["In-Reply-To"] = ids[-1]
            mail["References"] = " ".join(ids)
        mail.set_content(f"Synthetic body for {key}.")
        return mail.as_bytes()

    sent = datetime(2026, 1, 1, 12, tzinfo=UTC)
    async with disposable_dovecot(tmp_path) as (port, password, cert, context):
        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=10, ssl_context=context) as seed:
            assert seed.login("synthetic", password)[0] == "OK"
            assert seed.create("Filed")[0] == "OK"
            for folder, flags, wire in (
                ("Filed", r"(\Flagged)", message("root", "Opening topic", 0)),
                ("Filed", r"(\Seen \Answered)", message("middle", "Re: Opening topic", 1, ("root",))),
                ("Filed", None, message("unrelated", "Unrelated mail", 3)),
                ("INBOX", None, message("latest", "New reply topic", 2, ("root", "middle"))),
            ):
                assert seed.append(folder, flags, sent, wire)[0] == "OK"
            before = _snapshot(seed)

        inbox_epoch, inbox_flags = before["INBOX"]
        _, filed_flags = before["Filed"]
        latest_uid, = inbox_flags
        root_uid, middle_uid, _ = sorted(filed_flags)
        assert root_uid == latest_uid, "fixture must distinguish equal UIDs in separate folders"
        assert filed_flags[root_uid] == {b"\\Flagged"} and not inbox_flags[latest_uid]

        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        for key, value in {
            "imap_enabled": True, "imap_move_enabled": False, "mail_sync_on_start": False,
            "imap_host": "127.0.0.1", "imap_port": port, "imap_user": "synthetic",
            "imap_password": password, "app_auth_enabled": False,
        }.items():
            monkeypatch.setattr(settings, key, value)

        # Record only selection and FETCH on the real TLS connection, never login.
        selected = {}
        fetches = []
        send = _FolderProtocol.send

        def record(self, line, scrub=None):
            selection = re.match(r'^\S+\s+(?:EXAMINE|SELECT)\s+"?(\w+)"?$', line, re.I)
            if selection:
                selected[self] = selection[1].upper()
            fetch = _FETCH.match(line)
            if fetch:
                fetches.append((selected.get(self), fetch.groups()))
            return send(self, line, scrub)

        monkeypatch.setattr(_FolderProtocol, "send", record)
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
                params = {
                    "path": "INBOX", "uid_validity": inbox_epoch, "uids": str(latest_uid),
                    "live_only": True,
                }
                eager = await http.get(f"{API}/messages", params=params)
                assert eager.status_code == 200, eager.text
                assert {read[0] for read in _body_reads(fetches)} == {"INBOX", "FILED"}

                fetches.clear()
                lazy = await http.get(f"{API}/messages", params={**params, "layout": "lazy"})
                assert lazy.status_code == 200, lazy.text
                eager_data, lazy_data = eager.json(), lazy.json()
                assert lazy_data["thread_subject"] == eager_data["thread_subject"] == "Opening topic"
                assert lazy_data["partial"] == eager_data["partial"] is False

                def identities(data):
                    return [(card["folder"], card["uid"], card["subject"]) for card in data["messages"]]

                assert identities(lazy_data) == identities(eager_data) == [
                    ("INBOX", latest_uid, "New reply topic"),
                    ("Filed", middle_uid, "Re: Opening topic"),
                    ("Filed", root_uid, "Opening topic"),
                ]
                for data in (eager_data, lazy_data):
                    for card in data["messages"]:
                        folder = card["folder"]
                        assert card["mailbox_locations"] == [
                            {"folder": folder, "uid_validity": before[folder][0], "uid": card["uid"]},
                        ]

                assert {folder for folder, _ in fetches} == {"INBOX", "FILED"}
                lazy_reads = _body_reads(fetches)
                # The leading card is initially open; no collapsed card may cause a body read.
                assert all(
                    (folder, uid_mode, sequence) == ("INBOX", True, str(latest_uid))
                    for folder, uid_mode, sequence, _ in lazy_reads
                ), lazy_reads
                for card in lazy_data["messages"][1:]:
                    assert not card.get("body_text")
                    assert not card.get("formatted")
                target = lazy_data["messages"][-1]

                fetches.clear()
                expanded = await http.get(
                    f"{API}/message-body", headers={"X-Mail-Body-Binding": target["body_binding"]},
                )
                assert expanded.status_code == 200, expanded.text
                assert expanded.json()["body_text"].strip() == "Synthetic body for root."
                (folder, uid_mode, sequence, item), = _body_reads(fetches)
                assert (folder, uid_mode, sequence) == ("FILED", True, str(root_uid))
                assert item.upper().startswith("BODY.PEEK[")

                with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=10, ssl_context=context) as inspect:
                    assert inspect.login("synthetic", password)[0] == "OK"
                    assert _snapshot(inspect) == before

                # The explicit read action targets Filed, even though INBOX has
                # a different letter with the very same UID.
                for _ in range(2):
                    marked = await http.post("/api/workspace/message-read",
                                             headers={"Sec-Fetch-Site": "same-origin"},
                                             json={"read_binding": target["read_binding"]})
                    assert marked.status_code == 200, marked.text
                    assert marked.json()["is_read"] is True
        finally:
            await engine.dispose()

        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=10, ssl_context=context) as inspect:
            assert inspect.login("synthetic", password)[0] == "OK"
            expected = {**filed_flags, root_uid: filed_flags[root_uid] | {b"\\Seen"}}
            assert _snapshot(inspect) == {"INBOX": before["INBOX"], "Filed": (before["Filed"][0], expected)}
