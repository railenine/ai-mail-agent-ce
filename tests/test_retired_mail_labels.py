from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ArchivedFolderMembership, Email, Task, get_engine, init_db


def run_revision(connection):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/d2f74a9b6301_clear_automatic_labels.py"
    spec = spec_from_file_location("clear_automatic_labels", path)
    revision = module_from_spec(spec)
    spec.loader.exec_module(revision)
    with Operations.context(MigrationContext.configure(connection)):
        revision.upgrade()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_migration", [True, False], ids=["alembic", "local-startup"])
async def test_clear_only_automatic_labels(use_migration):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await init_db(engine)
        async with sessions.begin() as db:
            for name, metadata in [
                ("classified", dict(category="work", importance="high", is_classified=True,
                                    classification={"suggested_actions": ["reply"]})),
                ("fallback", dict(category="other", importance="medium", classification={"fallback": True})),
                ("imported", dict(importance="medium")),
                ("unlabeled", {}),
            ]:
                db.add(Email(message_id=name, sender="sender@example.test", **metadata))
            await db.flush()
            mail = await db.scalar(select(Email).where(Email.message_id == "classified"))
            mail.follow_up = "in_progress"
            mail.is_read = True
            mail.raw_archive_path = "example.eml"
            mail.imap_identifiers = [{"uid": 12}]
            db.add(ArchivedFolderMembership(email_id=mail.id, folder="Important", is_read=True))
            db.add(Task(email_id=mail.id, title="Manual task", priority="high"))

        for _ in range(2):
            if use_migration:
                async with engine.begin() as conn:
                    await conn.run_sync(run_revision)
            else:
                await init_db(engine)

        async with sessions.begin() as db:
            db.add(Email(message_id="new", sender="sender@example.test"))
            await db.flush()
            assert await db.scalar(text(
                "SELECT count(*) FROM emails WHERE classification IS NULL AND category IS NULL "
                "AND importance IS NULL AND NOT is_classified"
            )) == 5
            mail = await db.scalar(select(Email).where(Email.message_id == "classified"))
            assert (mail.follow_up, mail.is_read, mail.raw_archive_path, mail.imap_identifiers) == (
                "in_progress", True, "example.eml", [{"uid": 12}]
            )
            assert (await db.get(ArchivedFolderMembership, (mail.id, "Important"))).is_read
            assert await db.scalar(select(Task.priority).where(Task.email_id == mail.id)) == "high"
    finally:
        await engine.dispose()
