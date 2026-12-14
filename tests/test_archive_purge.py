"""Destructive actions run only against a fresh database and temporary files."""

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import folder_read, panel_login
from src.api.workspace import verified_imap_unread_counts
from src.db import ArchivedFolderMembership, Email, EmailMailbox, EmailReaderHeaders, Task, Thread, get_engine, init_db
from src.db.archive_models import ArchiveCleanup, ArchiveExclusion, ExcludedMailbox
from src.mail import archive_purge
from src.mail.archive_workspace import FolderCoverage
from test_folder_threading import panel  # noqa: F401

TRASH = "archive/trash"
PURGE = TRASH + "/purge"
RESTORE = "https://localhost/api/emails/archive-restore"


async def seed(sessions, root):
    stamp = datetime(2026, 12, 12, 12, 11, 10, 123456, tzinfo=UTC)
    async with sessions() as db:
        db.add_all([Thread(id=1, subject="Removed"), Thread(id=2, subject="Removed")])
        await db.flush()
        for i in [1, 2, 3]:
            digest = sha256(bytes([i])).hexdigest()
            path = root / digest[:2] / (digest + ".eml")
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(bytes([i]))
            directory = root / "attachments" / str(i)
            directory.mkdir(parents=True)
            (directory / "002-part.bin").write_bytes(b"fixture")
            db.add(Email(id=i, sender=f"{i}@example.test", subject=f"Subject {i}",
                         message_id=f"<{i}@example.test>", thread_id=2 if i == 2 else 1,
                         raw_archive_path=str(path), body_text="test", received_at=stamp,
                         archive_trashed_at=stamp + timedelta(seconds=i) if i < 3 else None))
            await db.flush()
            db.add_all([EmailMailbox(email_id=i, folder="INBOX", uid=i, uid_validity=45, last_seen_at=stamp),
                        ArchivedFolderMembership(email_id=i, folder="INBOX"),
                        EmailReaderHeaders(email_id=i, subject="Test")])
        db.add(Task(id=1, title="Separate task", email_id=1))
        await db.commit()


async def selected(http):
    listing = (await http.get(TRASH)).json()
    return [{"id": row["id"], "trashed_at": row["trashed_at"]} for row in listing["emails"]]


@pytest.mark.asyncio
async def test_group_purge_removes_only_selected_data(panel, tmp_path):
    http, sessions = panel
    await seed(sessions, tmp_path)
    items = await selected(http)
    assert len(items) == 2
    assert (await http.post(PURGE, json={"items": items})).json() == {"deleted": 2}
    assert not await selected(http)
    assert (await http.post(PURGE, json={"items": items})).status_code == 409
    assert (await http.post(RESTORE, json={"email_ids": [1]})).status_code == 404
    for url in (TRASH + "/1", TRASH + "/1/original", TRASH + "/2/attachments/1", "archive/1/original"):
        assert (await http.get(url)).status_code == 404
    assert [p.read_bytes() for p in tmp_path.rglob("*.eml")] == [bytes([3])]
    assert [p.parent.name for p in tmp_path.rglob("*.bin")] == ["3"]
    async with sessions() as db:
        for column in (Email.id, EmailReaderHeaders.email_id, ArchivedFolderMembership.email_id, EmailMailbox.email_id):
            assert list(await db.scalars(select(column))) == [3]
        assert not await db.get(Thread, 2)
        thread = await db.get(Thread, 1)
        assert thread.message_count == 1 and thread.participants == ["3@example.test"] and thread.subject == "Subject 3"
        assert (await db.get(Task, 1)).email_id is None
        assert set(await db.scalars(select(ExcludedMailbox.uid))) == {1, 2}
        assert set(await db.scalars(select(ArchiveExclusion.key))) == {
            "sha256:" + sha256(bytes([i])).hexdigest() for i in (1, 2)}
        assert not await db.scalar(select(ArchiveCleanup.email_id))
        assert await verified_imap_unread_counts(db, {"INBOX": FolderCoverage(45, 3, 3, b"")}) == {"INBOX": 3}


@pytest.mark.asyncio
async def test_mark_folder_seen_keeps_excluded_imap_counts_correct(panel, tmp_path, monkeypatch):
    http, sessions = panel
    await seed(sessions, tmp_path)
    assert (await http.post(PURGE, json={"items": await selected(http)})).json() == {"deleted": 2}
    monkeypatch.setattr(folder_read, "imap_targets", AsyncMock(return_value=(45, [1, 2])))
    monkeypatch.setattr(folder_read, "confirm_remote", AsyncMock(return_value={1}))
    scope = {"source": "imap", "path": "INBOX"}
    plan = (await http.post("folder-read/preview", json=scope)).json()
    result = await http.post("folder-read/apply", json={**scope, "token": plan["token"]})
    assert result.json() == {"count": 1, "pending": 1}
    async with sessions() as db:
        assert list(await db.scalars(select(ExcludedMailbox.uid).where(ExcludedMailbox.is_read))) == [1]
        assert await verified_imap_unread_counts(db, {"INBOX": FolderCoverage(45, 3, 3, b"")}) == {"INBOX": 2}


@pytest.mark.asyncio
async def test_purge_refuses_invalid_or_changed_selection_in_full(panel, tmp_path, monkeypatch):
    http, sessions = panel
    await seed(sessions, tmp_path)
    items = await selected(http)
    a, b = items
    for invalid in [[], [b, b], [dict(b, id=True)], [dict(b, id="1")], [dict(b, folder="INBOX")],
                    [{"id": 1}], [b] * 501]:
        assert (await http.post(PURGE, json={"items": invalid})).status_code == 422
    for i in (3, 55):
        assert (await http.post(PURGE, json={"items": [a, dict(b, id=i)]})).status_code == 409
    assert (await http.post(RESTORE, json={"email_ids": [b["id"]]})).status_code == 200
    assert (await http.post(PURGE, json={"items": items})).status_code == 409
    await http.post("https://localhost/api/emails/archive-trash", json={"email_ids": [b["id"]]})
    assert (await http.post(PURGE, json={"items": items})).status_code == 409
    valid = {"items": await selected(http)}
    assert (await http.post(PURGE, json=valid, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.post(PURGE, json=valid)).status_code == 401
    monkeypatch.setattr(panel_login, "valid_credentials", lambda *_: True)
    assert (await http.post(PURGE, json=valid, auth=("test", "test"))).status_code == 403
    assert len(list(tmp_path.rglob("*.eml"))) == len(list(tmp_path.rglob("*.bin"))) == 3
    async with sessions() as db:
        assert len(list(await db.scalars(select(Email.id)))) == 3
        assert not await db.scalar(select(ArchiveExclusion.key))


@pytest.mark.asyncio
async def test_shared_original_and_pending_cleanup(panel, tmp_path, monkeypatch):
    http, sessions = panel
    await seed(sessions, tmp_path)
    async with sessions() as db:
        shared = (await db.get(Email, 1)).raw_archive_path
        db.add(Email(id=4, sender="other@example.test", message_id="<other@test>", raw_archive_path=shared))
        await db.commit()
    item = next(i for i in await selected(http) if i["id"] == 1)
    with monkeypatch.context() as m:
        m.setattr(archive_purge, "remove_files", lambda *_: [])
        response = await http.post(PURGE, json={"items": [item]})
        assert response.json() == {"deleted": 1, "cleanup_pending": True}
    async with sessions() as db:
        assert await db.get(ArchiveCleanup, 1)
        assert not await db.get(Email, 1)
        assert await archive_purge.retry_purge_cleanup(db, tmp_path) == 0
        assert not await db.get(ArchiveCleanup, 1)
    assert not (tmp_path / "attachments" / "1").exists()
    assert len(list(tmp_path.rglob("*.eml"))) == 3


@pytest.mark.asyncio
async def test_invalid_file_reference_aborts_batch_before_deletion(panel, tmp_path):
    http, sessions = panel
    await seed(sessions, tmp_path)
    async with sessions() as db:
        (await db.get(Email, 1)).raw_archive_path = str(tmp_path / ".." / "unsafe.eml")
        await db.commit()
    before = await selected(http)
    assert (await http.post(PURGE, json={"items": before})).status_code == 503
    assert await selected(http) == before
    assert len(list(tmp_path.rglob("*.bin"))) == 3


@pytest.mark.asyncio
async def test_idle_only_fingerprint_and_legacy(panel):
    http, sessions = panel
    raw = sha256(b"before first scan").hexdigest()
    async with sessions() as db:
        for i in (7, 8):
            db.add(Email(id=i, sender="test@example.test", message_id=f"<{i}@test>",
                         archive_trashed_at=datetime.now(UTC)))
        await db.flush()
        db.add(EmailReaderHeaders(email_id=7, original_sha256=raw))
        await db.commit()
    assert (await http.post(PURGE, json={"items": await selected(http)})).json() == {"deleted": 2}
    async with sessions() as db:
        assert await archive_purge.is_excluded(db, raw, "<7@test>")
        assert not await archive_purge.is_excluded(db, "a" * 64, "<7@test>")
        assert await archive_purge.is_excluded(db, "a" * 64, "<8@test>")


@pytest.mark.asyncio
async def test_sqlite_stale_confirmation_rolls_back_whole_batch(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///" + str(tmp_path / "conflict.db"))
    try:
        await init_db(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        await seed(sessions, tmp_path)
        async with sessions() as db:
            dates = dict((await db.execute(select(Email.id, Email.archive_trashed_at).where(Email.id < 3))).all())
        original = asyncio.to_thread

        async def interleave(func, *args):
            if func is archive_purge.prepare_files:
                async with sessions.begin() as writer:
                    (await writer.get(Email, 2)).archive_trashed_at = dates[2] + timedelta(seconds=1)
            return await original(func, *args)

        monkeypatch.setattr(archive_purge.asyncio, "to_thread", interleave)
        async with sessions() as db:
            with pytest.raises(archive_purge.SelectionChanged):
                await archive_purge.purge_selection(db, tmp_path, dates)
        async with sessions() as db:
            assert set(await db.scalars(select(Email.id))) == {1, 2, 3}
            assert not await db.scalar(select(ArchiveCleanup.email_id))
            assert not await db.scalar(select(ArchiveExclusion.key))
            assert (await db.get(Task, 1)).email_id == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_sqlite_cannot_reuse_deleted_id(tmp_path):
    engine = get_engine("sqlite+aiosqlite:///" + str(tmp_path / "legacy.db"))
    try:
        from sqlalchemy.schema import CreateTable
        async with engine.begin() as conn:
            ddl = str(CreateTable(Email.__table__).compile(dialect=conn.dialect))
            await conn.exec_driver_sql(ddl.replace("AUTOINCREMENT", ""))
        await init_db(engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions.begin() as db:
            db.add(Email(id=30, message_id="old", sender="old@example.test"))
        async with sessions.begin() as db:
            await db.execute(delete(Email).where(Email.id == 30))
        await init_db(engine)
        async with sessions.begin() as db:
            new = Email(message_id="new", sender="new@example.test")
            db.add(new)
        assert new.id == 31
    finally:
        await engine.dispose()
