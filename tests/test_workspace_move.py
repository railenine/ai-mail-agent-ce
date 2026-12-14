from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import Settings, settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import EmailMailbox
from src.db.models import Email
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader
from src.mail.folders import parse_folders
from src.mail.imap_move import IMAPMoveError, IMAPMoveResult
from src.main import app


BASE = "/api/workspace/folders"
NOW = datetime(2026, 11, 27, tzinfo=UTC)
EARLIEST = NOW - timedelta(days=1)
SENDER = "synthetic@example.test"
REF = "<parent@example.test>"
WRITE_HEADERS = {"Sec-Fetch-Site": "same-origin"}


def location(folder, uid_validity, uid=7):
    return {"folder": folder, "uid_validity": uid_validity, "uid": uid}


INBOX_LOCATION = location("INBOX", 9)


async def inbox_messages(client, *, live_only, auth=None):
    response = await client.get(
        f"{BASE}/messages", params={"path": "INBOX", "uid_validity": 9, "uids": 7, "live_only": live_only},
        auth=auth,
    )
    assert response.status_code == 200
    return {item["folder"]: item for item in response.json()["messages"]}


async def move_payload(client, *, auth=None):
    listing = await client.get(f"{BASE}/threads", params={"path": "INBOX", "live_only": True}, auth=auth)
    assert listing.status_code == 200
    return {"source": {**INBOX_LOCATION, "account_key": listing.json()["account_key"]}, "destination_folder": "Projects"}


def header(uid, subject, key, received_at=NOW):
    message_id = f"<{key}@example.test>"
    return FolderHeader(uid, subject, SENDER, received_at, True, message_id, (message_id, REF))


@pytest.fixture
def server_supports_move():
    return True


@pytest_asyncio.fixture
async def move_client(monkeypatch, tmp_path, server_supports_move):
    for name, value in {
        "app_auth_enabled": False, "imap_enabled": True, "imap_move_enabled": False,
        "imap_host": "imap.example.test", "imap_user": SENDER, "imap_password": "synthetic",
        "mail_sync_on_start": True, "mail_storage_path": str(tmp_path), "secret_key": "synthetic-application-key",
    }.items():
        monkeypatch.setattr(settings, name, value)

    folders = parse_folders([
        b'() "/" "INBOX"', b'() "/" "Projects"', b'(\\Sent) "/" "Sent"',
        b'(\\Noselect) "/" "Parent"', b'(\\Trash) "/" "Waste"',
        b'(\\Drafts) "/" "Composing"', b'(\\Junk) "/" "Quarantine"',
    ])
    live = {
        "INBOX": (9, [header(7, "Inbox live", "inbox", EARLIEST)]),
        "Sent": (3, [header(7, "Sent live", "sent")]),
        "Projects": (13, [header(21, "Project live", "project")]),
    }
    move = AsyncMock(return_value=IMAPMoveResult(13, 22))

    class FakeIMAP:
        def __init__(self, *_):
            self.path = None

        async def connect(self, *, select_mailbox):
            assert not select_mailbox

        async def disconnect(self):
            pass

        async def list_folders(self):
            return folders

        async def discover_move_folders(self):
            return server_supports_move, folders

        async def folder_unread_counts(self, folders):
            return {"INBOX": 2}

        async def examine_folder(self, folder):
            self.path = folder.path
            epoch, headers = live.get(self.path, (1, []))
            return epoch, len(headers)

        async def browse_folder_headers(self, total, offset):
            end = max(0, total - offset)
            return live[self.path][1][max(0, end - FOLDER_WINDOW):end]

        browse_received_headers = browse_folder_headers

        async def find_message_id_headers(self, identifiers):
            _, headers = live.get(self.path, (1, []))
            return [item for item in headers if item.message_id in identifiers]

        async def find_thread_headers(self, anchors):
            _, headers = live.get(self.path, (1, []))
            return [item for item in headers if set(anchors).intersection(item.identifiers)], False

        async def browse_folder_messages(self, uids):
            _, headers = live.get(self.path, (1, []))
            return [{
                "uid": item.uid, "sender": item.sender, "received_at": item.received_at, "sent_at": item.received_at,
                "body_text": item.subject, "formatted": None, "attachments": [], "truncated": False,
                "unread": True, "subject": item.subject, "message_id": item.message_id,
                "identifiers": item.identifiers,
            } for item in headers if item.uid in uids]

        async def move_message(self, **kwargs):
            return await move(**kwargs)

    monkeypatch.setattr(workspace, "IMAPClient", FakeIMAP)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)

    async def database():
        async with sessions() as db:
            yield db

    async def archive_state():
        async with sessions() as db:
            rows = [
                (await db.execute(select(table).order_by(table.c.id))).all()
                for table in (Email.__table__, EmailMailbox.__table__)
            ]
        return rows, {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        original = tmp_path / "synthetic.eml"
        original.write_bytes(b"Subject: Synthetic\r\n\r\nSynthetic archive.")
        async with sessions() as db:
            for key, subject, locations in [
                ("inbox", "Inbox archive", [location("INBOX", 9), location("INBOX", 8), location("Alias", 17)]),
                ("sent", "Sent archive", [location("Sent", 3)]),
                ("old-project", "Project archive", [location("Projects", 6, 21)]),
            ]:
                email = Email(
                    message_id=f"<{key}@example.test>", sender=SENDER, subject=subject,
                    body_text=subject, received_at=EARLIEST if key == "inbox" else NOW,
                    imap_identifiers=[f"<{key}@example.test>", REF],
                    raw_archive_path=str(original),
                )
                db.add(email)
                await db.flush()
                db.add_all(EmailMailbox(email_id=email.id, last_seen_at=NOW, **item) for item in locations)
            await db.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            yield client, move, archive_state
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_move_is_opt_in_and_only_offers_suitable_imap_targets(monkeypatch, move_client):
    client, move, _ = move_client
    assert Settings.model_fields["imap_move_enabled"].default is False
    response = await client.get(BASE)
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["enabled"] and catalog["move_enabled"] is False
    assert next(folder for folder in catalog["folders"] if folder["path"] == "INBOX")["unread_count"] == 2
    assert all(folder["move_target"] is False for folder in catalog["folders"])
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    response = await client.get(BASE)
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["move_enabled"] is True
    targets = {folder["path"]: folder["move_target"] for folder in catalog["folders"]}
    assert {path: targets[path] for path in ("Projects", "Parent", "Waste", "Composing", "Quarantine")} == {
        "Projects": True, "Parent": False, "Waste": False, "Composing": False, "Quarantine": False,
    }
    payload = await move_payload(client)
    with monkeypatch.context() as disabled:
        disabled.setattr(settings, "imap_move_enabled", False)
        assert (await client.post(f"{BASE}/move", json=payload, headers=WRITE_HEADERS)).status_code == 409

    monkeypatch.setattr(settings, "imap_enabled", False)
    assert (await client.get(BASE)).json() == {"enabled": False, "move_enabled": False, "folders": []}
    assert (await client.post(f"{BASE}/move", json=payload, headers=WRITE_HEADERS)).status_code == 409
    move.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("server_supports_move", [False])
async def test_catalog_keeps_imap_folders_visible_when_server_lacks_move(monkeypatch, move_client):
    client, _, _ = move_client
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    response = await client.get(BASE)
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["enabled"] is True
    assert catalog["move_enabled"] is False
    assert {folder["path"]: folder["move_target"] for folder in catalog["folders"]} == dict.fromkeys(
        ("INBOX", "Projects", "Sent", "Parent", "Waste", "Composing", "Quarantine"), False,
    )


@pytest.mark.asyncio
async def test_legacy_move_requires_panel_auth_csrf_and_never_writes(monkeypatch, move_client):
    client, move, archive_state = move_client
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "synthetic-user")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("synthetic-panel-pass"))
    auth = ("synthetic-user", "synthetic-panel-pass")
    url = f"{BASE}/move"
    before = await archive_state()
    payload = await move_payload(client, auth=auth)

    assert (await client.post(url, json=payload, headers=WRITE_HEADERS)).status_code == 401
    for headers in ({}, {"Sec-Fetch-Site": "cross-site"}):
        assert (await client.post(url, json=payload, auth=auth, headers=headers)).status_code == 403
    for body in (payload, {}, {"source": INBOX_LOCATION}):
        response = await client.post(url, json=body, auth=auth, headers=WRITE_HEADERS)
        assert response.status_code == 409 and response.json()["detail"]["code"] == "preview_required"
    move.assert_not_awaited()
    assert await archive_state() == before


@pytest.mark.asyncio
async def test_live_only_refresh_bypasses_archive_for_listing_and_detail(move_client):
    client, _, _ = move_client
    for params, archived, epoch, title, project_label in [
        ({"path": "Projects"}, True, 6, "Inbox archive", "Project archive"),
        ({"path": "Projects", "live_only": True}, False, 13, "Inbox live", "Project live"),
    ]:
        response = await client.get(f"{BASE}/threads", params=params)
        assert response.status_code == 200
        listing = response.json()
        assert (listing["archived"], listing["uid_validity"]) == (archived, epoch)
        assert [thread["subject"] for thread in listing["threads"]] == [project_label]

        response = await client.get(f"{BASE}/messages", params={**params, "uid_validity": epoch, "uids": 21})
        assert response.status_code == 200
        detail = response.json()
        assert detail["thread_subject"] == title
        project = next(item for item in detail["messages"] if item["folder"] == "Projects")
        assert project["body_text"] == project_label
        assert (project["archive_id"] is not None) == archived
        assert project.get("move_source") is None
    stale = await client.get(
        f"{BASE}/messages", params={"path": "Projects", "live_only": True, "uid_validity": 6, "uids": 21},
    )
    assert stale.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("live_only", [False, True])
async def test_no_legacy_move_source_in_archive_or_live_details(
    monkeypatch, move_client, live_only,
):
    client, _, _ = move_client
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    messages = await inbox_messages(client, live_only=live_only)
    inbox = messages["INBOX"]
    assert inbox["uid"] == 7
    assert INBOX_LOCATION in inbox["mailbox_locations"]
    assert (inbox["archive_id"] is None) == live_only
    assert all("move_source" not in message for message in messages.values())
    assert location("INBOX", 8) in messages["INBOX"]["mailbox_locations"]
    assert location("Alias", 17) in messages["INBOX"]["mailbox_locations"]
    assert messages["Sent"]["uid"] == 7
    assert messages["Sent"].get("move_source") is None


@pytest.mark.asyncio
async def test_move_rejects_source_from_previous_imap_account_even_when_tuple_collides(monkeypatch, move_client):
    client, move, _ = move_client
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    previous = await move_payload(client)

    monkeypatch.setattr(settings, "imap_user", "different@example.test")
    current = await move_payload(client)
    assert previous["source"]["account_key"] != current["source"]["account_key"]

    url = f"{BASE}/move/preview"
    rejected = await client.post(url, json={"anchor": previous["source"], "destination_folder": "Projects"},
                                 headers=WRITE_HEADERS)
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "account_changed"
    move.assert_not_awaited()
