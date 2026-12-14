"""Additive HTTP order negotiation, without IMAP or a configured database."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader, group_headers
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPReceiptOrderFallback, IMAPReceiptOrderUnavailable, ReceiptHeaders
from src.mail.thread_counts import ThreadCount, count_live_threads


def _row(uid, minutes, subject=None):
    return FolderHeader(
        uid, subject or f"Message {uid}", "Sender <sender@example.test>",
        datetime(2026, 11, 27, tzinfo=UTC) + timedelta(minutes=minutes), False, None, (),
    )


class _Mailbox:
    def __init__(self):
        self.rows = [_row(uid, uid) for uid in range(1, FOLDER_WINDOW)] + [
            _row(FOLDER_WINDOW, -1, "Topic"),
            _row(FOLDER_WINDOW + 1, -2, "Re: Topic"),
        ]
        self.total = len(self.rows)
        self.failure = None
        self.fail_offset = None
        self.calls = []

    async def connect(self, *, select_mailbox):
        assert not select_mailbox

    async def disconnect(self):
        pass

    async def list_folders(self):
        return [MailboxFolder("Filed", "/", True)]

    async def examine_folder(self, folder):
        assert folder.path == "Filed"
        return 71, self.total

    async def browse_received_headers(self, total, offset):
        self.calls.append(("received", offset))
        if self.failure and (self.fail_offset is None or self.fail_offset == offset):
            raise self.failure
        page = sorted(self.rows, key=lambda h: h.received_at, reverse=True)
        return ReceiptHeaders(page[offset:offset + FOLDER_WINDOW], self.rows)

    async def browse_server_headers(self, total, offset):
        self.calls.append(("server", offset))
        end = max(0, len(self.rows) - offset)
        return self.rows[max(0, end - FOLDER_WINDOW):end]

    async def browse_folder_uid_headers(self, uids):
        self.calls.append(("uid", uids))
        return [row for row in self.rows if row.uid in uids]


@pytest.fixture
def order_api(monkeypatch):
    mailbox = _Mailbox()
    app = FastAPI()
    app.include_router(workspace.router, prefix="/api/workspace")
    app.dependency_overrides[workspace.get_db] = lambda: None
    monkeypatch.setattr(workspace.settings, "imap_enabled", True)
    monkeypatch.setattr(workspace.settings, "imap_move_enabled", False)
    monkeypatch.setattr(workspace.settings, "mail_sync_on_start", False)
    monkeypatch.setattr(workspace, "IMAPClient", lambda *_: mailbox)
    count_evidence = []

    async def count(client, folder, folders, epoch, total, headers, offset, groups, **evidence):
        count_evidence.append((offset, evidence))
        return [ThreadCount(len(group)) for group in groups]

    monkeypatch.setattr(workspace, "count_live_threads", count)
    return app, mailbox, count_evidence


async def _get(app, **params):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        return await client.get("/api/workspace/folders/threads", params={"path": "Filed", **params})


def _uids(page):
    return [uid for thread in page["threads"] for uid in thread["uids"]]


async def test_late_mode_change_requires_restart_and_server_continuation_keeps_all_uids(order_api):
    app, mailbox, counted = order_api
    mailbox.failure = IMAPReceiptOrderFallback("bad late INTERNALDATE", scanned=1)
    mailbox.fail_offset = FOLDER_WINDOW
    first = (await _get(app)).json()
    assert first["order_mode"] == "received"
    assert FOLDER_WINDOW in _uids(first) and FOLDER_WINDOW + 1 not in _uids(first)
    assert counted[0] == (
        None, {"complete_source": mailbox.rows, "source_other_uids": None, "discarded_headers": 0},
    )

    late = (await _get(app, offset=FOLDER_WINDOW, order_mode="received")).json()
    assert late["order_mode"] == "server"
    assert counted[1] == (
        FOLDER_WINDOW, {"complete_source": None, "source_other_uids": None, "discarded_headers": 1},
    )
    assert set(_uids(late)) & set(_uids(first))  # appending it would both repeat and miss UIDs
    assert FOLDER_WINDOW + 1 not in _uids(first) + _uids(late)

    restarted = (await _get(app, order_mode="server")).json()
    continued = (await _get(app, offset=FOLDER_WINDOW, order_mode="server")).json()
    assert restarted["order_mode"] == continued["order_mode"] == "server"
    assert restarted["threads"][0]["uids"] == [FOLDER_WINDOW, FOLDER_WINDOW + 1]
    assert restarted["threads"][0]["subject"] == "Re: Topic"  # original highest-UID representative
    assert restarted["threads"][1]["uids"] == [FOLDER_WINDOW - 1]
    assert sorted(_uids(restarted) + _uids(continued)) == list(range(1, FOLDER_WINDOW + 2))
    assert mailbox.calls == [
        ("received", 0), ("received", FOLDER_WINDOW), ("server", FOLDER_WINDOW),
        ("server", 0), ("server", FOLDER_WINDOW),
    ]


@pytest.mark.parametrize("error", [IMAPReceiptOrderUnavailable("wrong UID"), ConnectionError("lost"), TimeoutError()])
async def test_transport_and_identity_errors_do_not_retry_as_server_order(order_api, error):
    app, mailbox, _ = order_api
    mailbox.failure = error
    response = await _get(app)
    assert response.status_code == 503
    assert mailbox.calls == [("received", 0)]


async def test_server_mode_is_additive_and_invalid_query_fails_without_imap(order_api):
    app, mailbox, _ = order_api
    assert (await _get(app, order_mode="other")).status_code == 422
    assert not mailbox.calls
    mailbox.failure = IMAPReceiptOrderFallback("SORT unavailable for this size")
    response = await _get(app)
    assert response.status_code == 200
    assert response.json()["order_mode"] == "server"
    assert mailbox.calls == [("received", 0), ("server", 0)]


@pytest.mark.parametrize("complete", [False, True])
async def test_counts_reuse_verified_chronological_headers_without_rereading_seed_window(complete):
    mailbox = _Mailbox()
    folders = await mailbox.list_folders()
    # One half of the thread is outside the visible chronological page.
    headers = [mailbox.rows[-2]]
    groups = group_headers(headers)
    required = tuple(row.uid for row in mailbox.rows if row not in headers)
    counts = await count_live_threads(
        mailbox, folders[0], folders, 71, mailbox.total, headers, None, groups,
        complete_source=mailbox.rows if complete else None,
        source_other_uids=None if complete else required,
    )
    assert counts == [ThreadCount(2)]
    assert mailbox.calls == ([] if complete else [("uid", list(required))])
