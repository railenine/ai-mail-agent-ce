"""Flag date migration on a disposable SQLite database or isolated PostgreSQL schema."""
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db import Email, get_engine, init_db
from src.db.archive_models import LiveMailMark
from src.db.models import Base
from src.mail.message_marks import change_flag


def migrate(connection, action):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/f4e3b2ca1100_flag_times.py"
    spec = spec_from_file_location("flag_times", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration.op = Operations(MigrationContext.configure(connection))
    getattr(migration, action)()
    for table in ("emails", "live_mail_marks"):
        columns = {c["name"] for c in inspect(connection).get_columns(table)}
        fields = {"flagged_at", "changed_at", "flag_version"}
        assert columns & fields == (fields if action == "upgrade" else set())


def legacy_rows():
    return [
        Email(id=1, message_id="<test@example.test>", sender="s@example.test", follow_up="in_progress"),
        LiveMailMark(account="fixture", folder="INBOX", epoch=1, uid=2, subject="Test", sender="s@example.test",
                     received_at=datetime(2026, 1, 1, tzinfo=UTC), follow_up="in_progress", unread=True),
    ]


async def check_migration(engine):
    """Run on a fresh SQLite database or create a private schema in a local test PostgreSQL."""
    async with engine.connect() as conn:
        tx = await conn.begin()
        try:
            if conn.dialect.name == "postgresql":
                schema = "flag_test_" + uuid4().hex
                await conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
                await conn.exec_driver_sql(f"SET LOCAL search_path TO {schema}")
                assert (await conn.exec_driver_sql("SELECT current_schema()")).scalar_one() == schema
            else:
                assert conn.dialect.name == "sqlite" and engine.url.database == ":memory:"
            await conn.run_sync(lambda c: Base.metadata.create_all(c, checkfirst=False))
            async with AsyncSession(conn) as db:
                db.add_all(legacy_rows())
                await db.flush()
                db.expunge_all()
                await conn.run_sync(migrate, "downgrade")
                await conn.run_sync(migrate, "upgrade")
                for model in (Email, LiveMailMark):
                    row = (await db.scalars(select(model))).one()
                    assert row.follow_up == "in_progress" and row.flag_version is None
                    assert row.flagged_at is row.changed_at is None
                    assert change_flag(row, "done")
                    await db.flush()
                    await db.refresh(row)
                    assert row.flagged_at is None and row.changed_at and row.flag_version
                    version = row.flag_version
                    assert change_flag(row, None) and change_flag(row, "in_progress")
                    await db.flush()
                    await db.refresh(row)
                    assert row.flagged_at == row.changed_at and row.flagged_at and row.flag_version != version
                    if conn.dialect.name == "postgresql":
                        assert row.changed_at.utcoffset().total_seconds() == 0
                await conn.run_sync(migrate, "downgrade")
                for table in ("emails", "live_mail_marks"):
                    assert (await conn.exec_driver_sql(f"SELECT follow_up FROM {table}")).scalar_one() == "in_progress"
        finally:
            if tx.is_active:
                await tx.rollback()


@pytest.mark.asyncio
async def test_flag_migration_preserves_existing_flags():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await check_migration(engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_startup_without_alembic(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'fixture.db'}"
    engine = get_engine(url)
    try:
        # Reconstruct the pre-sync schema. It predates triggers referencing flag_version.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as db:
            db.add_all(legacy_rows())
            await db.commit()
        async with engine.begin() as conn:
            await conn.run_sync(migrate, "downgrade")
        await init_db(engine)
        async with AsyncSession(engine) as db:
            for model in (Email, LiveMailMark):
                row = (await db.scalars(select(model))).one()
                assert row.follow_up == "in_progress" and row.flagged_at is row.changed_at is None
                assert change_flag(row, "done")
            await db.commit()
    finally:
        await engine.dispose()
    engine = get_engine(url)
    try:
        await init_db(engine)
        async with AsyncSession(engine) as db:
            for model in (Email, LiveMailMark):
                row = (await db.scalars(select(model))).one()
                assert row.follow_up == "done" and row.flagged_at is None and row.changed_at and row.flag_version
    finally:
        await engine.dispose()
