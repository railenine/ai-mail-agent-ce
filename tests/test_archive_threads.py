"""Archive grouping uses stored headers even if a message has no current IMAP folder."""

from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import JSON, Column, DateTime, Integer, MetaData, Table, Text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.mail import archive_threads as archive


headers = Table(
    "stored_headers", MetaData(),
    Column("id", Integer, primary_key=True), Column("message_id", Text),
    Column("subject", Text), Column("sender", Text), Column("received_at", DateTime),
    Column("imap_identifiers", JSON),
)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(headers.metadata.create_all)
        async with AsyncSession(engine) as session:
            yield session
    finally:
        await engine.dispose()


async def add(db, i, subject=None, own=None, refs=()):
    await db.execute(headers.insert().values(
        id=i, message_id=own or f"<m{i}@example.test>", subject=subject or f"Topic {i}",
        sender="member@example.test", received_at=datetime(2026, 1, 1) + timedelta(hours=i),
        imap_identifiers=list(refs),
    ))


@pytest.mark.asyncio
async def test_ambiguous_identifier_keeps_messages_separate(db):
    await add(db, 1)
    await add(db, 2, own="sha256:example", refs=["<m1@example.test>"])
    await add(db, 3, refs=["<m1@example.test>"])
    for i in (1, 2, 3):
        members, partial, _ = await archive.resolve_archive_group(db, i, [], headers.c)
        assert partial and [m.uid for m in members] == [i]


@pytest.mark.asyncio
async def test_movement_folder_uses_cargo_rules(db):
    await add(db, 1, "Груз №22")
    await add(db, 2, "NOV 7, груз 22")
    await add(db, 3, "NOV 7")
    await add(db, 4, "Груз 33")
    members, _, _ = await archive.resolve_archive_group(db, 1, ["Архив/Перемещения"], headers.c)
    assert [m.uid for m in members] == [1, 2, 3]


@pytest.mark.asyncio
async def test_detached_anchor_and_index_limit(db, monkeypatch):
    with pytest.raises(LookupError):
        await archive.resolve_archive_group(db, 1, [], headers.c)
    await add(db, 1)
    await add(db, 2, refs=["<m1@example.test>"])
    members, partial, _ = await archive.resolve_archive_group(db, 2, [], headers.c)
    assert not partial and [m.uid for m in members] == [1, 2]
    monkeypatch.setattr(archive, "MAX_INDEX_ROWS", 1)
    with pytest.raises(archive.ArchiveIndexLimit):
        await archive.resolve_archive_group(db, 1, [], headers.c)


def test_html_text_excludes_hidden_script():
    visible, status = archive._html_text("<p>Visible</p><script>hidden</script>")
    assert status == "html_text" and "Visible" in visible and "hidden" not in visible
