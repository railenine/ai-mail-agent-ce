from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import EmailMailbox
from src.db.models import Email
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader
from src.mail.folders import MailboxFolder


FOLDER = "Filed"
EPOCH = 71
LISTING = "/api/workspace/folders/threads"
BASE_TIME = datetime(2025, 1, 3, 12, tzinfo=UTC)


def header(uid, minute, subject, sender, *references):
    message_id = f"<{uid}@example.test>"
    return FolderHeader(
        uid=uid, subject=subject, sender=f"{sender} <{sender.lower()}@example.test>",
        received_at=BASE_TIME + timedelta(minutes=minute), unread=False,
        message_id=message_id, identifiers=(*references, message_id),
    )


NEWEST = header(4, 30, "Newly received", "Alex")
THREAD_MIDDLE = header(6, 10, "Re: Original topic", "Morgan", "<90@example.test>")
REPRESENTATIVE = header(8, 20, "Re: Revised topic", "Blair", "<90@example.test>")
THREAD_OPENING = header(90, 5, "Original topic", "Casey")
MOVED_OLDER = header(99, 0, "Older mail filed later", "Devon")
OTHER_FOLDER_REPLY = header(200, 100, "Re: Cross-folder update", "Ellis", "<90@example.test>")
FILED = [NEWEST, THREAD_MIDDLE, REPRESENTATIVE, THREAD_OPENING, MOVED_OLDER]


class FolderMailbox:
    def __init__(self):
        self.folders = [MailboxFolder(path, "/", True) for path in (FOLDER, "Projects")]
        self.rows = {FOLDER: FILED, "Projects": [OTHER_FOLDER_REPLY]}

    async def discover_move_folders(self):
        return True, self.folders

    async def examine_folder(self, folder):
        self.selected = folder.path
        return EPOCH, len(self.rows[self.selected])

    async def browse_folder_headers(self, total, offset=0):
        end = max(0, total - offset)
        return self.rows[self.selected][max(0, end - FOLDER_WINDOW):end]

    async def browse_received_headers(self, total, offset=0):
        assert total == len(self.rows[self.selected])
        ordered = sorted(self.rows[self.selected], key=lambda row: row.received_at, reverse=True)
        return ordered[offset:offset + FOLDER_WINDOW]


@pytest_asyncio.fixture
async def folder_api(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    app = FastAPI()
    app.include_router(workspace.router, prefix="/api/workspace")

    async def database():
        async with sessions() as session:
            yield session

    @asynccontextmanager
    async def unexpected_imap():
        pytest.fail("archive listing must not open an IMAP session")
        yield

    app.dependency_overrides[get_db] = database
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(workspace, "imap_session", unexpected_imap)
    try:
        await init_db(engine)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield client, sessions
    finally:
        await engine.dispose()


async def listing(client, **params):
    response = await client.get(LISTING, params={"path": FOLDER, **params})
    assert response.status_code == 200, response.text
    return response.json()


def assert_row_metadata(row, expected):
    assert (row["subject"], row["sender"]) == (expected.subject, expected.sender)
    received_at = datetime.fromisoformat(row["received_at"])
    if received_at.tzinfo is None:  # SQLite does not preserve timezone information.
        received_at = received_at.replace(tzinfo=UTC)
    assert received_at == expected.received_at


@pytest.mark.asyncio
async def test_live_folder_orders_rows_by_latest_local_receipt_without_reordering_move_uids(monkeypatch, folder_api):
    client, _ = folder_api
    mailbox = FolderMailbox()

    @asynccontextmanager
    async def imap_session():
        yield mailbox

    monkeypatch.setattr(workspace, "imap_session", imap_session)
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    page = await listing(client, live_only="true")

    assert page["account_key"]
    assert page["uid_validity"] == EPOCH
    assert (page["total"], page["scanned"], page["has_more"]) == (5, 5, False)
    group = next(row for row in page["threads"] if REPRESENTATIVE.uid in row["uids"])
    # Preserve physical UID order: the final UID is still the UI's MOVE anchor.
    assert group["uids"] == [6, 8, 90]
    assert_row_metadata(group, REPRESENTATIVE)
    assert [row["uids"] for row in page["threads"]] == [[4], [6, 8, 90], [99]]


@pytest.mark.asyncio
async def test_archived_folder_sorts_by_receipt_before_slicing_pages(monkeypatch, folder_api):
    client, sessions = folder_api
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    fillers = [header(uid, uid - 69, f"Unrelated topic {uid}", "Finn") for uid in range(100, 149)]
    async with sessions() as db:
        for folder, rows in ((FOLDER, [*FILED, *fillers]), ("Projects", [OTHER_FOLDER_REPLY])):
            for row in rows:
                email = Email(
                    message_id=row.message_id, subject=row.subject, sender=row.sender,
                    received_at=row.received_at, imap_identifiers=list(row.identifiers),
                )
                db.add(EmailMailbox(
                    email=email, folder=folder, uid=row.uid, uid_validity=EPOCH, is_read=True,
                    last_seen_at=BASE_TIME + timedelta(days=2 if row == MOVED_OLDER else 1),
                ))
        await db.commit()

    first = await listing(client)
    second = await listing(client, offset=50)
    assert first["archived"] and second["archived"]
    assert first["uid_validity"] == second["uid_validity"] == EPOCH
    assert (first["total"], first["scanned"], first["has_more"]) == (52, 50, True)
    assert (second["total"], second["scanned"], second["has_more"]) == (52, 2, False)
    assert [row["uids"] for row in first["threads"]] == [[uid] for uid in range(148, 99, -1)] + [[4]]
    assert [row["uids"] for row in second["threads"]] == [[8], [99]]
    group, moved = second["threads"]
    assert group["message_count"] == 4
    assert_row_metadata(group, REPRESENTATIVE)
    assert_row_metadata(moved, MOVED_OLDER)
