from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import get_db, get_engine, init_db
from src.db.archive_models import AgentFolder, EmailMailbox
from src.db.models import Email
from src.mail.folder_browse import FolderHeader
from src.mail.folders import MailboxFolder
from src.main import app


BASE = "/api/workspace"
EPOCHS = {"INBOX": 101, "Projects": 202}
pytestmark = pytest.mark.asyncio


def message(uid, hour, subject, key, *ancestors):
    identifiers = tuple(f"<{item}@example.test>" for item in (*ancestors, key))
    return FolderHeader(
        uid, subject, f"{key}@example.test", datetime(2026, 11, 27, hour, tzinfo=UTC),
        False, identifiers[-1], identifiers,
    )


# The opener arrived later than its first reply (e.g. filed or copied later).
ROOT = message(8, 10, "Original proposal", "root")
EARLIEST = message(15, 9, "First surviving update", "early", "root")
INBOX_REPLY = message(7, 11, "INBOX reply", "reply", "root", "early")
UNRELATED = message(12, 12, "Unrelated mail", "other")
FORWARD = message(15, 13, "Fwd: INBOX alias", "forward", "root", "early", "reply")


def location(path, header):
    return {"folder": path, "uid_validity": EPOCHS[path], "uid": header.uid}


def utc_timestamp(value):
    timestamp = datetime.fromisoformat(value)
    # SQLite returns the stored UTC value without an offset.
    return timestamp.astimezone(UTC) if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)


@pytest_asyncio.fixture
async def panel(monkeypatch, tmp_path):
    for key, value in {
        "app_auth_enabled": False, "imap_enabled": True, "imap_move_enabled": True,
        "mail_sync_on_start": True, "imap_user": "synthetic@example.test",
        "secret_key": "synthetic", "mail_storage_path": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, key, value)

    @asynccontextmanager
    async def open_panel(*, root_available, seed_archive=True, flatten_threads=True):
        headers = {
            "INBOX": [INBOX_REPLY, UNRELATED, FORWARD],
            "Projects": [ROOT, EARLIEST] if root_available else [EARLIEST],
        }
        commands = []

        class SyntheticMail:
            async def list_folders(self):
                return [MailboxFolder(path, "/", True) for path in headers]

            async def discover_move_folders(self):
                return True, await self.list_folders()

            async def examine_folder(self, folder):
                self.selected = folder.path
                commands.append(("examine", self.selected))
                return EPOCHS[self.selected], len(headers[self.selected])

            async def browse_folder_headers(self, total, offset=0):
                assert total == len(headers[self.selected])
                commands.append(("browse", self.selected, offset))
                return headers[self.selected][:total - offset]

            browse_received_headers = browse_folder_headers

            async def find_thread_headers(self, identifiers):
                # Model exact header matches, not a pre-resolved conversation.
                commands.append(("find thread", self.selected))
                return [header for header in headers[self.selected]
                         if set(identifiers).intersection(header.identifiers)], False

            async def find_message_id_headers(self, identifiers):
                commands.append(("find message-id", self.selected))
                return [header for header in headers[self.selected] if header.message_id in identifiers]

            async def sender_headers(self, addresses):
                commands.append(("find sender", self.selected))
                senders = set(addresses)
                return [header for header in headers[self.selected] if header.sender in senders], False

            async def browse_folder_messages(self, uids):
                commands.append(("body", self.selected))
                return [{
                    "uid": header.uid, "subject": header.subject, "sender": header.sender,
                    "message_id": header.message_id, "identifiers": header.identifiers,
                    "received_at": header.received_at, "sent_at": sent_at(header),
                    "body_text": "Synthetic message", "formatted": None, "attachments": [],
                    "truncated": False, "unread": False,
                } for header in headers[self.selected] if header.uid in uids]

        @asynccontextmanager
        async def imap():
            yield SyntheticMail()

        engine = get_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def database():
            async with sessions() as db:
                yield db

        monkeypatch.setattr(workspace, "imap_session", imap)
        monkeypatch.setitem(app.dependency_overrides, get_db, database)
        try:
            await init_db(engine)
            async with sessions() as db:
                ids = {}
                for path, items in headers.items():
                    for header in items if seed_archive else ():
                        email = Email(
                            message_id=header.message_id, imap_identifiers=list(header.identifiers),
                            subject=header.subject, sender=header.sender, received_at=header.received_at,
                        )
                        db.add(email)
                        await db.flush()
                        ids[header.message_id] = email.id
                        db.add(EmailMailbox(email_id=email.id, last_seen_at=header.received_at,
                                            **location(path, header)))
                agent = AgentFolder(
                    name="Filtered INBOX messages", flatten_threads=flatten_threads,
                    filters=[{"field": "subject", "operator": "contains", "value": "INBOX"}],
                )
                db.add(agent)
                await db.commit()

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            ) as client:
                yield client, agent.id, ids, commands
        finally:
            await engine.dispose()

    return open_panel


def sent_at(header):
    return header.received_at.replace(hour=8) if header is ROOT else header.received_at


@pytest.mark.parametrize("live_only", [True, False], ids=["live", "archive"])
@pytest.mark.parametrize("root_available", [True, False], ids=["root", "earliest-fallback"])
async def test_imap_list_uses_latest_inbox_subject_but_reader_uses_opening_subject(panel, live_only, root_available):
    async with panel(root_available=root_available, seed_archive=not live_only) as (client, _, _, commands):
        params = {"path": "INBOX", "live_only": live_only}
        response = await client.get(f"{BASE}/folders/threads", params=params)
        assert response.status_code == 200
        listing = response.json()
        assert listing["archived"] is not live_only
        assert listing["uid_validity"] == EPOCHS["INBOX"]
        assert commands == ([
            ("examine", "INBOX"), ("browse", "INBOX", 0), ("examine", "INBOX"),
            ("examine", "Projects"), ("browse", "Projects", 0), ("examine", "Projects"),
        ] if live_only else [])
        row, unrelated = listing["threads"]
        assert row["uids"] == ([INBOX_REPLY.uid, FORWARD.uid] if live_only else [FORWARD.uid])
        assert unrelated["uids"] == [UNRELATED.uid]
        assert unrelated["message_count"] == 1 and not unrelated["message_count_partial"]
        assert row["subject"] == FORWARD.subject
        assert row["sender"] == FORWARD.sender
        assert utc_timestamp(row["received_at"]) == FORWARD.received_at

        response = await client.get(f"{BASE}/folders/messages", params={
            **params, "uid_validity": listing["uid_validity"], "uids": ",".join(map(str, row["uids"])),
        })
        assert response.status_code == 200
        detail = response.json()
        assert not detail["partial"]
        expected = [("INBOX", FORWARD), ("INBOX", INBOX_REPLY), ("Projects", EARLIEST)]
        if root_available:
            expected.append(("Projects", ROOT))
        expected.sort(key=lambda item: sent_at(item[1]) if live_only else item[1].received_at, reverse=True)
        assert len(detail["messages"]) == len(expected) == row["message_count"]
        assert not row["message_count_partial"]
        for card, (path, header) in zip(detail["messages"], expected):
            assert card["subject"] == header.subject
            assert utc_timestamp(card["received_at"]) == header.received_at
            assert utc_timestamp(card["sent_at"]) == (sent_at(header) if live_only else header.received_at)
            observed = location(path, header)
            assert (card["folder"], card["uid"]) == (path, header.uid)
            assert card["mailbox_locations"] == [observed]
            assert card["move_anchor"] == (
                {**observed, "account_key": listing["account_key"]} if live_only else None
            )
        expected_title = (ROOT if root_available else EARLIEST).subject
        assert detail["thread_subject"] == expected_title


@pytest.mark.parametrize("root_available", [True, False], ids=["root", "earliest-fallback"])
async def test_grouped_agent_list_uses_anchor_subject_but_reader_uses_opening_subject(panel, root_available):
    async with panel(root_available=root_available, flatten_threads=False) as (client, agent_id, ids, _):
        url = f"{BASE}/agent-folders/{agent_id}/threads"
        response = await client.get(url)
        assert response.status_code == 200
        listing = response.json()
        assert listing["total"] == 1
        [row] = listing["threads"]
        expected = [FORWARD, INBOX_REPLY, EARLIEST] + ([ROOT] if root_available else [])
        assert (row["anchor_id"], row["subject"], row["message_count"]) == (
            ids[FORWARD.message_id], FORWARD.subject, len(expected),
        )
        response = await client.get(f'{url}/{row["anchor_id"]}/messages')
        assert response.status_code == 200
        detail = response.json()
        assert detail["thread_subject"] == (ROOT if root_available else EARLIEST).subject
        assert {card["archive_id"]: card["subject"] for card in detail["messages"]} == {
            ids[header.message_id]: header.subject for header in expected
        }


async def test_flattened_agent_folder_keeps_individual_subjects_and_anchors(panel):
    async with panel(root_available=True) as (client, agent_id, ids, _):
        url = f"{BASE}/agent-folders/{agent_id}/threads"
        response = await client.get(url)
        assert response.status_code == 200
        listing = response.json()
        assert listing["total"] == 2
        newest, older = listing["threads"]
        for row, header in [(newest, FORWARD), (older, INBOX_REPLY)]:
            assert (row["anchor_id"], row["subject"], row["message_count"]) == (
                ids[header.message_id], header.subject, 1,
            )
            response = await client.get(f'{url}/{row["anchor_id"]}/messages')
            assert response.status_code == 200
            [card] = response.json()["messages"]
            assert (card["archive_id"], card["subject"], card["uid"]) == (
                row["anchor_id"], header.subject, header.uid,
            )
        assert (await client.get(f"{url}/{ids[ROOT.message_id]}/messages")).status_code == 404
