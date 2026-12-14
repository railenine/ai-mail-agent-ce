from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import message_trash as api, panel_login
from src.api.workspace_reader import LiveCard, issue_read_selector
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db, get_engine, init_db
from src.mail.folders import parse_folders
from src.mail.imap_client import IMAPClient
from src.mail.imap_move import IMAPMoveError, IMAPMoveResult, listed_trash
from src.main import app


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///" + str(tmp_path / "panel.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    async with sessions() as db:
        for i in range(1, 4):
            db.add(Email(id=i, sender="synthetic", message_id=str(i), raw_archive_path="a"*64+".eml"))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="INBOX", last_live_epoch=9 if i < 3 else None))
            if i < 3:
                db.add(EmailMailbox(email_id=i, folder="INBOX", uid=i, uid_validity=9, last_seen_at=datetime.now(UTC)))
        await db.commit()
    folders = parse_folders([b'() "/" INBOX', rb'(\Trash) "/" "Waste"'])
    coverage = {f.path: SimpleNamespace(validity=9) for f in folders}
    index = SimpleNamespace(live_uids={"INBOX": {i: SimpleNamespace(id=i, uid_validity=9) for i in (1, 2)}})
    snapshot = SimpleNamespace(folders=folders, index=index, move_enabled=True, coverage=coverage)
    monkeypatch.setattr(api.workspace_archive, "current", lambda db: snapshot)
    monkeypatch.setattr(api.workspace_archive, "refresh_visibility", AsyncMock())
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))
    move = AsyncMock(side_effect=lambda loc: IMAPMoveResult(9, loc["uid"]+10))

    @asynccontextmanager
    async def imap(**kwargs):
        yield SimpleNamespace(client=SimpleNamespace(protocol=SimpleNamespace(move_send_attempted=False)),
                              trash_message=move)

    async def connection():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, connection)
    monkeypatch.setattr(api.workspace, "imap_session", imap)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost/api/workspace/message-trash/",
            headers={"sec-fetch-site": "same-origin"},
        ) as http:
            yield SimpleNamespace(http=http, sessions=sessions, move=move, folders=folders)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_mixed_selection_and_replay_after_restore(panel):
    binding = issue_read_selector(LiveCard(panel.folders[0], 9, 1, False))
    selection = {"messages": [{"read_binding": binding}, {"archive_id": 1}, {"archive_id": 3}]}
    r = await panel.http.post("preview", json=selection)
    assert r.status_code == 200, r.text
    data = r.json()
    assert (data["archive_count"], data["imap_count"], data["imap_available"]) == (2, 1, True)
    assert [(x["archive"], x["imap"]) for x in data["items"]] == [(True, True), (False, False), (True, False)]
    invalid = [dict(x) for x in data["items"]]
    invalid[-1]["imap"] = True
    assert (await panel.http.post("apply", json={"scope": "both", "items": invalid})).status_code == 422
    panel.move.assert_not_called()
    action = {"scope": "both", "items": data["items"]}
    results = (await panel.http.post("apply", json=action)).json()["results"]
    assert [(r["archive"], r["imap"]) for r in results] == [("done", "done"), ("skipped", "skipped"), ("done", "skipped")]
    assert (await panel.http.post("http://localhost/api/emails/archive-restore", json={"email_ids": [1]})).status_code == 200
    assert (await panel.http.post("apply", json=action)).json()["results"] == results
    async with panel.sessions() as db:
        assert (await db.get(Email, 1)).archive_trashed_at is None
        assert (await db.get(ArchivedFolderMembership, (1, "INBOX"))).last_live_epoch is None
        assert (await db.get(Email, 3)).archive_trashed_at is not None
    panel.move.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "status"), [("imap_unavailable", "failed"), ("move_uncertain", "unknown")])
async def test_retry_only_unfinished(panel, code, status):
    payload = (await panel.http.post("preview", json={"messages": [{"archive_id": 1}]})).json()
    action = {"scope": "both", "items": payload["items"]}
    panel.move.side_effect = [IMAPMoveError(code), IMAPMoveResult(9, 11)]
    row = (await panel.http.post("apply", json=action)).json()["results"][0]
    assert (row["archive"], row["imap"]) == ("done", status)
    action["items"][0]["archive"] = False
    retry = (await panel.http.post("apply", json=action)).json()["results"][0]
    expected = "done" if status == "failed" else "unknown"
    assert (retry["archive"], retry["imap"]) == ("skipped", expected)
    assert panel.move.await_count == (2 if status == "failed" else 1)


@pytest.mark.asyncio
async def test_offline_preview_cancel_and_owner_guard(panel, monkeypatch):
    monkeypatch.setattr(settings, "imap_move_enabled", False)
    payload = {"messages": [{"archive_id": 1}]}
    preview = (await panel.http.post("preview", json=payload)).json()
    assert (preview["archive_count"], preview["imap_count"], preview["imap_available"]) == (1, 0, False)
    monkeypatch.setattr(settings, "app_auth_username", "second-owner")
    assert (await panel.http.post("apply", json={"scope": "archive", "items": preview["items"]})).status_code == 409
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    assert (await panel.http.post("preview", json=payload)).status_code == 403
    async with panel.sessions() as db:
        assert (await db.get(Email, 1)).archive_trashed_at is None
    panel.move.assert_not_called()


def test_trash_identification():
    folders = parse_folders([b'() "/" INBOX', b'() "/" Trash', rb'(\Trash) "/" "Mine"'])
    assert listed_trash(folders).path == "Mine"
    assert listed_trash(parse_folders([b'() "/" Trash'])).path == "Trash"
    for rows in ([b'() "/" INBOX'], [b'() "/" Trash', b'() "/" Bin'], [rb'(\Trash) "/" A', rb'(\Trash) "/" B']):
        with pytest.raises(IMAPMoveError, match="trash_unavailable"):
            listed_trash(parse_folders(rows))


@pytest.mark.asyncio
async def test_archive_digest_checks_each_bounded_imap_chunk(monkeypatch):
    from src.mail import imap_client

    monkeypatch.setattr(imap_client, "SECTION_CHUNK_BYTES", 3)
    client = IMAPClient("localhost", 993, "test", "test")
    responses = [[b"1 FETCH (UID 4 RFC822.SIZE 5 BODY[]<0> {3}", b"abc", b")"],
                 [b"1 FETCH (UID 4 RFC822.SIZE 5 BODY[]<3> {2}", b"de", b")"]]
    client._fetch_section_lines = AsyncMock(side_effect=responses)
    digest = sha256(b"abcde").hexdigest()
    assert await client._matches_trash_original(4, digest)
    client._fetch_section_lines = AsyncMock(side_effect=responses)
    assert not await client._matches_trash_original(3, digest)
