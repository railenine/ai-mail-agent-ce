from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from src.api import workspace, workspace_move
from src.config import settings
from src.db import get_db
from src.mail.folder_browse import FolderHeader
from src.mail.folders import parse_folders
from src.main import app


BASE = "/api/workspace/folders"
WHEN = datetime(2026, 11, 27, 10, 30, tzinfo=UTC)
UID = 7
EPOCHS = {"INBOX": 11, "Projects": 22, "Posted": 33, "Holding": 44, "Filed": 55}
ROOT = "<root@example.test>"
pytestmark = pytest.mark.asyncio


def location(folder, epoch=None):
    return {"folder": folder, "uid_validity": epoch or EPOCHS[folder], "uid": UID}


class SyntheticMail:
    """The same UID exists in several live folders, including related messages."""

    def __init__(self):
        self.rows = [b'() "/" INBOX', b'() "/" Projects', b'(\\Sent) "/" Posted',
                     b'(\\Trash) "/" Holding', b'() "/" Filed']
        self.epochs = EPOCHS.copy()
        self.supported = True
        self.selected = None
        self.examines = []
        self.searches = []
        self.fetches = []
        self.move_message = AsyncMock()

    async def list_folders(self):
        return parse_folders(self.rows)

    async def discover_move_folders(self):
        return self.supported, await self.list_folders()

    async def move_folder_listing(self):
        return self.rows[:]

    def header(self):
        folder = self.selected
        message_id = ROOT if folder == "INBOX" else f"<{folder}@example.test>"
        return FolderHeader(UID, f"Fixture from {folder}", "sender@example.test", WHEN,
                            False, message_id, tuple(dict.fromkeys((ROOT, message_id))))

    async def examine_folder(self, folder):
        self.selected = folder.path
        self.examines.append(folder.path)
        return self.epochs[folder.path], int(folder.path != "Filed")

    async def examine_move_folder(self, folder, **kwargs):
        return await self.examine_folder(folder)

    async def search_move_uids(self, uids=None, **kwargs):
        self.searches.append((self.selected, uids))
        found = {UID} if self.selected != "Filed" else set()
        return found if uids is None else found & uids

    async def fetch_move_headers(self, uids):
        self.fetches.append((self.selected, uids))
        return [self.header()] if UID in uids and self.selected != "Filed" else []

    async def find_thread_headers(self, identifiers):
        return ([self.header()] if self.selected != "Filed" and ROOT in identifiers else []), False

    async def sender_headers(self, addresses):
        return [], False

    async def browse_folder_messages(self, uids):
        header = self.header()
        return [{
            "uid": UID, "sender": header.sender, "subject": header.subject, "message_id": header.message_id,
            "identifiers": header.identifiers, "received_at": WHEN, "sent_at": None, "body_text": header.subject,
            "formatted": None, "attachments": [], "truncated": False, "unread": False,
        }] if UID in uids else []


@pytest_asyncio.fixture
async def panel(monkeypatch, tmp_path):
    for key, value in {
        "imap_enabled": True, "imap_move_enabled": True, "mail_sync_on_start": False,
        "app_auth_enabled": False, "imap_user": "synthetic@example.test", "secret_key": "synthetic",
        "mail_storage_path": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, key, value)
    mail = SyntheticMail()

    @asynccontextmanager
    async def session():
        yield mail

    class Database:
        async def scalar(self, statement):
            return None  # The fixture has no archive-only folder reservations.

        async def execute(self, statement):
            # One exact live location maps to legacy image aliases with a reused
            # UID in another folder and an old UIDVALIDITY for this same folder.
            return [(3, "INBOX", 8, UID), (3, "Projects", 21, UID), (3, "Projects", 22, UID)]

    monkeypatch.setitem(app.dependency_overrides, get_db, Database)
    monkeypatch.setattr(workspace, "imap_session", session)
    monkeypatch.setattr(workspace_move, "store", workspace_move.PreviewStore())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                 headers={"Sec-Fetch-Site": "same-origin"}) as client:
        yield client, mail


async def read_cards(client, *, live_only=True, inbox_epoch=EPOCHS["INBOX"]):
    response = await client.get(f"{BASE}/messages", params={
        "path": "INBOX", "uid_validity": inbox_epoch, "uids": UID, "live_only": str(live_only).lower(),
    })
    assert response.status_code == 200
    return {card["folder"]: card for card in response.json()["messages"]}


async def preview(client, anchor, destination="Filed"):
    return await client.post(f"{BASE}/move/preview", json={
        "scope": "message", "anchor": anchor, "destination_folder": destination,
    })


async def confirm(client, plan, *, row_id=None, include_sent=False):
    return await client.post(f"{BASE}/move/confirm", json={
        "preview_id": plan["preview_id"], "selected_row_ids": [row_id or plan["rows"][0]["row_id"]],
        "include_sent": include_sent,
    })


async def test_live_cards_bind_exact_folder_epoch_before_image_aliases(panel):
    client, _ = panel
    cards = await read_cards(client)
    account = cards["INBOX"]["move_anchor"]["account_key"]
    assert len(account) == 64
    for folder in ("INBOX", "Projects", "Posted"):
        assert cards[folder]["move_anchor"] == {**location(folder), "account_key": account}
    assert cards["Holding"].get("move_anchor") is None
    assert location("Projects", 21) in cards["Projects"]["mailbox_locations"]
    assert location("INBOX", 8) in cards["Projects"]["mailbox_locations"]
    assert cards["Projects"]["image_email_id"] == 3


async def test_archive_and_live_without_move_capability_have_no_card_anchor(panel, monkeypatch):
    client, mail = panel
    archive = {**(await read_cards(client))["Projects"], "archive_id": 3}
    archive.pop("move_anchor", None)
    archived_read = AsyncMock(return_value={
        "messages": [archive], "partial": False, "thread_subject": archive["subject"],
    })
    monkeypatch.setattr(workspace, "_read_archived_folder_messages", archived_read)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    mail.examines.clear()
    assert (await read_cards(client, live_only=False))["Projects"].get("move_anchor") is None
    archived_read.assert_awaited_once()
    assert not mail.examines

    archived_read.return_value = None
    assert all(card.get("move_anchor") is None for card in (await read_cards(client, live_only=False)).values())
    assert mail.examines  # A successful live fallback still is not an explicit live detail request.
    mail.supported = False
    cards = await read_cards(client)
    assert all(card.get("move_anchor") is None for card in cards.values())
    assert cards["Projects"]["image_email_id"] == 3


@pytest.mark.parametrize("inbox_epoch", [11, 22])
async def test_single_preview_skips_census_and_confirm_moves_only_exact_card(panel, inbox_epoch):
    client, mail = panel
    # Even when another folder reuses both numbers, it must never be searched
    # or supply the row that will be confirmed for the open Projects card.
    mail.epochs["INBOX"] = inbox_epoch
    cards = await read_cards(client, inbox_epoch=inbox_epoch)
    mail.examines.clear()
    response = await preview(client, cards["Projects"]["move_anchor"])
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    plan = response.json()
    [row] = plan["rows"]
    assert (row["folder"], row["subject"], row["state"]) == ("Projects", "Fixture from Projects", "eligible")
    assert set(mail.examines) == {"Projects", "Filed"}
    assert mail.searches and all(search == ("Projects", {UID}) for search in mail.searches)
    assert mail.fetches and all(fetch == ("Projects", {UID}) for fetch in mail.fetches)
    mail.move_message.assert_not_awaited()

    response = await preview(client, cards["INBOX"]["move_anchor"])
    assert response.status_code == 200
    inbox_plan = response.json()
    assert (await confirm(client, plan, row_id=inbox_plan["rows"][0]["row_id"])).status_code == 422
    mail.move_message.assert_not_awaited()
    response = await preview(client, cards["Projects"]["move_anchor"])
    assert response.status_code == 200
    plan = response.json()
    [row] = plan["rows"]
    response = await confirm(client, plan)
    assert response.status_code == 200
    assert response.json() == {"results": [{"row_id": row["row_id"], "status": "moved"}]}
    mail.move_message.assert_awaited_once_with(
        source_folder="Projects", source_uidvalidity=22, uid=UID, destination_folder="Filed",
        expected_destination_uidvalidity=55, include_sent=False,
    )


@pytest.mark.parametrize("when", ["preview", "confirm"])
async def test_reused_uid_in_new_epoch_is_not_moved(panel, when):
    client, mail = panel
    anchor = (await read_cards(client))["Projects"]["move_anchor"]
    if when == "confirm":
        response = await preview(client, anchor)
        assert response.status_code == 200
        plan = response.json()
    mail.epochs["Projects"] += 1  # The same UID still exists in this folder.
    response = await (preview(client, anchor) if when == "preview" else confirm(client, plan))
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "stale_source"
    mail.move_message.assert_not_awaited()


async def test_sent_opt_in_and_protected_source_apply_to_message_scope(panel):
    client, mail = panel
    cards = await read_cards(client)
    sent = cards["Posted"]["move_anchor"]
    protected_destination = await preview(client, cards["Projects"]["move_anchor"], destination="Posted")
    assert protected_destination.status_code == 403
    assert protected_destination.json()["detail"]["code"] == "protected_destination"
    protected = await preview(client, {**sent, **location("Holding")})
    # Refusal may occur at preview or through a nonselectable preview row.
    if protected.status_code == 200:
        [row] = protected.json()["rows"]
        assert row["state"] == "protected"
        assert (await confirm(client, protected.json(), include_sent=True)).status_code == 422
    else:
        assert protected.status_code == 403
        assert protected.json()["detail"]["code"] == "protected_source"
    response = await preview(client, sent)
    assert response.status_code == 200
    plan = response.json()
    [row] = plan["rows"]
    assert row["state"] == "sent_opt_in"
    assert (await confirm(client, plan)).status_code == 422
    mail.move_message.assert_not_awaited()
    response = await preview(client, sent)
    assert response.status_code == 200
    plan = response.json()
    [row] = plan["rows"]
    response = await confirm(client, plan, include_sent=True)
    assert response.json() == {"results": [{"row_id": row["row_id"], "status": "moved"}]}
    mail.move_message.assert_awaited_once_with(
        source_folder="Posted", source_uidvalidity=33, uid=UID, destination_folder="Filed",
        expected_destination_uidvalidity=55, include_sent=True,
    )
