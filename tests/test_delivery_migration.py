"""Check both local upgrades and the reversible Alembic step on a populated B1 database."""
from datetime import UTC, date, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ComposeDraft, get_engine, init_db


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_delivery_upgrade_preserves_draft_and_reply_wait(local):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/d47c6849a209_delivery_queue.py"
    spec = spec_from_file_location("delivery_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    def run(conn, direction):
        migration.op = Operations(MigrationContext.configure(conn))
        getattr(migration, direction)()

    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)
    try:
        await init_db(engine)
        async with sessions() as db:
            db.add(ComposeDraft(id="test", owner="owner", lookup_key="test", source={}, mode="new",
                                version=3, status="draft", to=["user@example.test"], cc=[], bcc=[],
                                wait_email="user@example.test", wait_date=date(2040, 1, 1), wait_timezone="UTC",
                                subject="sample", body="body", attachments=[], attachment_ids=[],
                                updated_at=datetime.now(UTC)))
            await db.commit()
        async with engine.begin() as conn:
            await conn.run_sync(run, "downgrade")
            if not local:
                await conn.run_sync(run, "upgrade")
        if local:
            await init_db(engine)
            await init_db(engine)
        async with engine.begin() as conn:
            indexes = await conn.run_sync(lambda c: inspect(c).get_indexes("compose_drafts"))
            assert [i["column_names"] for i in indexes
                    if i["name"] == "ix_compose_queue"] == [["owner", "status", "scheduled_at", "id"]]
        async with sessions() as db:
            row = await db.get(ComposeDraft, "test")
            assert (row.version, row.status, row.body) == (3, "draft", "body")
            assert row.wait_email == row.to[0] and row.wait_date == date(2040, 1, 1)
            assert row.scheduled_at is row.timezone is row.delivery_identity is None
    finally:
        await engine.dispose()
