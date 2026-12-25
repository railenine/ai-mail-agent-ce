"""Private annotations belong only to the owner's cookie session, never to the mail."""
import asyncio
from datetime import UTC, datetime
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from src.api import panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.mail import personal_store
from src.mail.archive_workspace import workspace_archive
from test_folder_threading import panel, seed  # noqa: F401


NOTE = {"kind": "note", "scope": "message", "ids": [1], "text": "PRIVATE\n- [x] Review"}
TITLE = {"kind": "title", "scope": "thread", "ids": [1, 2], "text": "PRIVATE title"}


async def create(http, payload):
    response = await http.post("personal", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


async def indexed(http):
    response = await http.get("personal")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return response.json()


@pytest.mark.asyncio
async def test_personal_entry_is_private_even_with_other_mail_access(panel, monkeypatch, caplog):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 3)
    note = await create(http, NOTE)
    title = await create(http, TITLE)
    assert note["subject"] == title["subject"] == "Счёт #1"
    assert title["folders"] == sorted(["Закупки", "Отправленные"])
    assert "anchors" not in note
    if os.name == "posix":
        assert personal_store._path().stat().st_mode & 0o077 == 0
    async with sessions() as db:
        first = await db.get(Email, 1)
        assert first.subject == "Счёт #1" and first.body_text == "совпадение" and not first.is_read
    for field in ("app_auth_username", "imap_user"):
        with monkeypatch.context() as context:
            context.setattr(settings, field, "other@example.test")
            assert (await indexed(http))["items"] == []
            result = await http.delete(f"personal/{note['id']}?version=1")
            assert result.status_code == 409
    assert len((await indexed(http))["items"]) == 2
    assert (await http.post("personal", json=NOTE, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.get("personal", headers={"Authorization":"Bearer invalid-test-token"})).status_code == 401
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    # Even a valid Basic credential is not an authenticated panel session.
    auth = ("user", "synthetic")
    assert (await http.get("personal", auth=auth)).status_code == 403
    assert (await http.post("personal", auth=auth, json=NOTE)).status_code == 403
    assert (await http.post("personal/resolve", auth=auth, json={"keys":[]})).status_code == 403
    assert (await http.delete(f"personal/{note['id']}?version=1", auth=auth)).status_code == 403
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_moving_archived_mail_retains_identity_not_its_old_uid(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 3)
        db.add(EmailMailbox(email_id=1, folder="Закупки", uid_validity=6, uid=2, last_seen_at=datetime.now(UTC)))
        await db.commit()
    note = await create(http, NOTE)
    before = await indexed(http)
    old = {"folder":"Закупки", "uid_validity":6, "uid":2}
    new = {"folder":"Перенос", "uid_validity":17, "uid":18}
    assert note["live_keys"] == [dict(old, id=1)]
    async with sessions() as db:
        member = await db.get(ArchivedFolderMembership, (1, "Закупки"))
        member.folder = "Перенос"
        link = await db.scalar(select(EmailMailbox))
        link.folder, link.uid_validity, link.uid = "Перенос", 17, 18
        await db.commit()
    after = await indexed(http)
    assert before["revision"] != after["revision"]
    assert after["items"] == [dict(note, folders=["Перенос"], live_keys=[dict(new, id=1)])]
    query = {"keys":[old, new, dict(new, uid_validity=16), new]}
    assert (await http.post("personal/resolve", json=query)).json() == {"ids":[None, 1, None, 1]}
    monkeypatch.setattr(workspace_archive, "verified_catalog", lambda db: SimpleNamespace(
        coverage={"Перенос": SimpleNamespace(validity=18)}))
    assert (await http.post("personal/resolve", json=query)).json() == {"ids":[None] * 4}
    assert (await indexed(http))["items"][0]["live_keys"] == []


@pytest.mark.asyncio
async def test_thread_survives_partial_loss_but_never_attaches_to_reused_id(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 3)
    note = await create(http, NOTE)
    title = await create(http, TITLE)
    async with sessions() as db:
        original = await db.get(Email, 1)
        original.archive_trashed_at = datetime.now(UTC)
        await db.commit()
        visible, = (await indexed(http))["items"]
        assert visible["id"] == title["id"] and visible["ids"] == [2] and visible["subject"] == "Счёт #2"
        edit = await create(http, dict(TITLE, ids=[2], id=title["id"], version=1, pinned=True))
        assert edit["ids"] == [2] and edit["pinned"]
        original.archive_trashed_at = None
        await db.commit()
        restored = (await indexed(http))["items"]
        assert len(restored) == 2 and restored[0]["ids"] == [1, 2]
        original.raw_archive_path = "different.eml"
        await db.commit()
    assert (await indexed(http))["items"] == [edit]
    for payload, record in ((NOTE, note), (TITLE, edit)):
        result = await http.post("personal", json=dict(payload, id=record["id"], version=record["version"]))
        assert result.status_code == 409
    # Owner explicitly resolves a split to another group with a verified original.
    moved = await create(http, dict(TITLE, ids=[3], id=title["id"], version=2))
    assert moved["ids"] == [3] and moved["subject"] == "Счёт #3"
    assert (await http.post("personal", json=dict(NOTE, ids=[22]))).status_code == 409


@pytest.mark.asyncio
async def test_versioned_pin_edit_delete_and_draft_preserve_the_other_version(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 3)
    original = await create(http, NOTE)
    update = dict(NOTE, id=original["id"], version=1, pinned=True)
    first, second = await asyncio.gather(
        http.post("personal", json=dict(update, text="tab one")),
        http.post("personal", json=dict(update, text="tab two")),
    )
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    saved = next(r.json() for r in (first, second) if r.status_code == 200)
    assert saved["pinned"] and saved["version"] == 2
    draft = await create(http, dict(NOTE, kind="draft", edit_id=saved["id"], edit_version=1))
    assert (await indexed(http))["items"] == [saved, draft]
    assert (await http.delete(f"personal/{saved['id']}?version=1")).status_code == 409
    assert (await http.delete(f"personal/{saved['id']}?version=2")).json() == {"ok":True}
    assert (await indexed(http))["items"] == [draft]


@pytest.mark.asyncio
async def test_title_conflict_rolls_back_and_input_errors_never_echo_content(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 4)
    title = await create(http, TITLE)
    alt = await create(http, dict(TITLE, ids=[3]))
    for payload in (dict(TITLE, ids=[2, 4]), dict(TITLE, id=alt["id"], version=1, ids=[2, 3])):
        response = await http.post("personal", json=payload)
        assert response.status_code == 409 and "PRIVATE" not in response.text
    assert {r["id"] for r in (await indexed(http))["items"]} == {title["id"], alt["id"]}
    for payload in (
        dict(TITLE, text="PRIVATE\nnewline"), dict(TITLE, text="PRIVATE"*23),
        dict(NOTE, ids=[1, 2]), dict(NOTE, ids=[True]), dict(NOTE, text="PRIVATE"*2300),
        dict(NOTE, id=alt["id"]), dict(NOTE, version=1), dict(NOTE, owner="other"),
    ):
        result = await http.post("personal", json=payload)
        assert result.status_code == 422 and "PRIVATE" not in result.text
    path = personal_store._path()
    path.write_bytes(b"corrupted")
    assert (await http.get("personal")).status_code == 503
    assert (await http.post("personal", json=NOTE)).status_code == 503
    assert path.read_bytes() == b"corrupted"
