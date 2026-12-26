"""D8. Project membership never changes the mailbox, even with late arrivals."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from src.api import mail_projects, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, Email, EmailReaderHeaders
from src.mail import archive_threads
from test_folder_threading import panel, RULES, seed  # noqa: F401
from test_mail_context import add_message

pytestmark = pytest.mark.asyncio


async def ok(http, action, **data):
    response = await http.post("projects/" + action, json=data)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    return response.json()


async def test_project_cross_folder_membership_tasks_participants_and_revisions(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        await add_message(db, 1, subject="Поставка", body_text="PRIVATE BODY", follow_up="todo")
        await add_message(db, 2, subject="RE: Поставка", folder="Sent", date=4, follow_up="in_progress",
                          imap_identifiers=["<1@example.test>"])
        db.add(EmailReaderHeaders(email_id=2, to_addresses=["Alice <buyer@example.test>"],
                                  cc_addresses=["manager@example.test"]))
        await add_message(db, 3, subject="Other", follow_up="done")
        await add_message(db, 4, subject="Other", archive_trashed_at=datetime.now(timezone.utc))
    hits = await ok(http, "search", q="пОСТавка")
    assert len(hits["items"]) == 1 and hits["items"][0]["id"] == 2 and hits["items"][0]["count"] == 2
    assert len((await ok(http, "search", q=""))["items"]) == 2
    assert (await ok(http, "search", q="private1"))["items"][0]["id"] == 1
    assert (await http.get("projects")).json() == {"items": []}
    first = await ok(http, "save", name="  Test   ", add=1)
    assert first["name"] == "Test" and first["version"] == first["count"] == 1
    key = first["id"]
    assert (await http.get("projects")).json() == {"items": [first]}
    snapshot = await ok(http, "detail", id=key)
    assert not snapshot["partial"] and snapshot["ids"] == [2, 1]
    assert [r["status"] for r in snapshot["tasks"]] == ["in_progress", "todo"]
    assert {p["email"] for p in snapshot["participants"]} == {
        "buyer@example.test", "manager@example.test", "private1@example.test", "private2@example.test"}
    assert "PRIVATE BODY" not in str(snapshot)
    assert snapshot["threads"][0]["folder"] == "INBOX"
    assert (await http.post("projects/save", json={"id": key, "version": 1, "add": 2})).status_code == 409
    assert (await http.post("projects/save", json={"id": key, "version": 1, "add": 4})).status_code == 404
    async with sessions.begin() as db:
        await add_message(db, 5, date=5, subject="Late reply", imap_identifiers=["<2@example.test>"])
    changed = await ok(http, "detail", id=key)
    assert changed["revision"] != snapshot["revision"] and changed["ids"] == [5, 2, 1]
    assert (await ok(http, "related", ids=[5]))["items"] == [dict(id=key, name="Test")]
    assert not (await ok(http, "related", ids=[3, 4]))["items"]
    assert (await ok(http, "save", id=key, version=1, add=3))["count"] == 2
    assert (await http.post("projects/save", json={"id": key, "version": 1, "name": "stale"})).status_code == 409
    assert (await ok(http, "save", id=key, version=2, name="Renamed"))["name"] == "Renamed"
    assert (await ok(http, "save", id=key, version=3, remove=1))["count"] == 1
    assert (await ok(http, "detail", id=key))["ids"] == [3]
    assert not (await ok(http, "related", ids=[1, 2]))["items"]
    async with sessions.begin() as db:
        for i in [1, 2, 3, 5]:
            mail = await db.get(Email, i)
            assert not mail.is_read and not mail.archive_trashed_at
            assert not (await db.get(ArchivedFolderMembership, (i, "Sent" if i == 2 else "INBOX"))).is_read
    monkeypatch.setattr(settings, "imap_user", "other@example.test")
    assert (await http.get("projects")).json() == {"items": []}
    assert (await http.post("projects/detail", json={"id": key})).status_code == 404


async def test_replaced_and_trashed_anchors_can_be_unlinked_but_never_read(panel):
    http, sessions = panel
    async with sessions.begin() as db:
        await add_message(db, 1)
    key = (await ok(http, "save", name="Test", add=1))["id"]
    for change in ({"raw_archive_path": "new.eml"}, {"raw_archive_path": "synthetic/1.eml",
                                                        "archive_trashed_at": datetime.now(timezone.utc)}):
        async with sessions.begin() as db:
            row = await db.get(Email, 1)
            for field, value in change.items():
                setattr(row, field, value)
        project = await ok(http, "detail", id=key)
        assert not project["ids"] and project["partial"] and project["threads"][0]["unavailable"]
        assert not project["participants"] and not project["tasks"] and "private1" not in str(project)
        assert not (await ok(http, "related", ids=[1]))["items"]
    assert not (await ok(http, "save", id=key, remove=1, version=1))["count"]


async def test_folder_specific_branch_uses_existing_rules(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db)
    saved = await http.put("folder-threading", params={"path": "Закупки"},
                           json={"mode": "rules", "rules": RULES, "revision": 0})
    assert saved.status_code == 200
    key = (await ok(http, "save", name="Invoices", add=15, folder_path="Закупки"))["id"]
    detail = await ok(http, "detail", id=key)
    assert set(detail["ids"]) == set(range(1, 16))
    assert detail["threads"][0]["folder_path"] == "Закупки"
    assert (await ok(http, "related", ids=[2]))["items"][0]["id"] == key


async def test_project_limit_retains_each_anchor_and_groups_match_the_linked_reader(panel, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        await add_message(db, 1, subject="Поставка")
        await add_message(db, 2, subject="Предложение", imap_identifiers=["<1@example.test>"])
        await add_message(db, 3, subject="Груз 173", folder="Перемещения")
    key = (await ok(http, "save", name="Combined", add=1))["id"]
    await ok(http, "save", id=key, version=1, add=3)
    monkeypatch.setattr(mail_projects, "MAX_MESSAGES", 3)
    complete = await ok(http, "detail", id=key)
    assert not complete["partial"]
    async with sessions() as db:
        for thread in complete["threads"]:
            group, _, _ = await mail_projects.workspace.linked_thread_headers(db, thread["id"])
            assert set(thread["ids"]) == {m.uid for m in group}
    monkeypatch.setattr(mail_projects, "MAX_MESSAGES", 2)
    limited = await ok(http, "detail", id=key)
    assert limited["partial"] and set(limited["ids"]) == {1, 3}
    assert limited["revision"] != complete["revision"]


async def test_snapshot_bounds_auth_and_validation(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        await seed(db)
    monkeypatch.setattr(mail_projects, "PAGE", 3)
    a, b = await ok(http, "search"), await ok(http, "search", offset=3)
    assert a["more"] and len(a["items"]) == 3
    assert not {r["id"] for r in a["items"]}.intersection(r["id"] for r in b["items"])
    monkeypatch.setattr(archive_threads, "MAX_INDEX_ROWS", 2)
    assert (await http.post("projects/search", json={})).status_code == 503
    for invalid in [{}, {"name": " "}, {"name": "x", "remove": 1}, {"name": "x", "add": True},
                    {"add": 1}, {"name": "x", "folder_path": "INBOX"}, {"id": "a"*32, "name": "x"}]:
        assert (await http.post("projects/save", json=invalid)).status_code == 422
    assert (await http.post("projects/save", json={"name": "x"},
                            headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.get("projects")).status_code == 401
    assert (await http.post("projects/detail", json={"id": "a"*32})).status_code == 401
