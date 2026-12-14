"""Reader metadata must not change historical monitor behavior."""

import os
from pathlib import Path
import secrets
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import Email, EmailReaderHeaders, Thread, get_engine, init_db
from src.mail import monitor
from src.mail.imap_client import IMAPClient
from src.mail.reader_headers import HEADER_LIMIT, ReaderHeaders


async def fetched(headers):
    raw = b"Message-ID: <id@test>\r\nFrom: sender@test\r\n" + headers + b"\r\n\r\nbody"
    imap = IMAPClient("unused", 0, "unused", "")
    fetch = AsyncMock(return_value=SimpleNamespace(result="OK", lines=[b"", bytearray(raw)]))
    imap.client = SimpleNamespace(fetch=fetch)
    data = await imap.fetch_message("10")
    fetch.assert_awaited_once_with("10", "(BODY.PEEK[])")
    return data


@pytest.mark.asyncio
async def test_cc_only_and_bounded_headers():
    data = await fetched(b"Cc: copied@test")
    assert data["recipients"] == ["", "copied@test"]
    assert data["reader_headers"] == ReaderHeaders(None, (), ("copied@test",))
    data = await fetched(b"To: visible@test\r\nX-Padding: " + b"x" * HEADER_LIMIT)
    assert data["reader_headers"] == ReaderHeaders()


@pytest.mark.asyncio
async def test_monitor_atomic_retry_and_structured_addresses(monkeypatch):
    engine = get_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(monitor, "AsyncSessionLocal", sessions)
    data = await fetched(
        b"To: =?utf-8?Q?decoy=40test=2C_Alice?= <real@test>\r\n"
        b"To: second@test\r\nCc: copied@test\r\nBcc: private@test\r\nSubject: Re: topic"
    )
    worker = monitor.EmailMonitor(None)
    try:
        await init_db(engine)
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TRIGGER fail_headers BEFORE INSERT ON email_reader_headers "
                                    "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"))
        await worker._process_message(data)
        async with sessions() as session:
            for model in (Thread, Email, EmailReaderHeaders):
                assert await session.scalar(select(func.count()).select_from(model)) == 0
            await session.execute(text("DROP TRIGGER fail_headers"))
            await session.commit()
        await worker._process_message(data)
        await worker._process_message(data)
        async with sessions() as session:
            email = (await session.scalars(select(Email))).one()
            row = (await session.scalars(select(EmailReaderHeaders))).one()
            assert row.email_id == email.id
            assert row.subject == "Re: topic"
            assert row.to_addresses == ['"decoy@test, Alice" <real@test>', "second@test"]
            assert row.cc_addresses == ["copied@test"]
            assert email.recipients == ["decoy@test, Alice  <real@test>", "copied@test"]
            assert "private@test" not in repr(data)
            await session.execute(delete(Email))
            assert await session.scalar(select(func.count()).select_from(EmailReaderHeaders)) == 0
    finally:
        await engine.dispose()


PREVIOUS = "a8f3e1b5c9d2"
REVISION = "ce24a1398f01"
SEED = ("INSERT INTO emails (message_id, sender, recipients, received_at, is_classified, is_read, is_archived) "
        "VALUES ('keep', 'sender@test', '[]', CURRENT_TIMESTAMP, false, false, false),"
        "('remove', 'sender@test', '[]', CURRENT_TIMESTAMP, false, false, false)")


def migration_roundtrip(sql):
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
    command.upgrade(config, PREVIOUS)
    sql(SEED)
    command.upgrade(config, REVISION)
    assert sql("SELECT count(*) FROM email_reader_headers") == "0"
    sql("INSERT INTO email_reader_headers (email_id) SELECT id FROM emails")
    sql("DELETE FROM emails WHERE message_id = 'remove'")
    assert sql("SELECT count(*) FROM email_reader_headers") == "1"
    command.downgrade(config, PREVIOUS)
    assert sql("SELECT version_num FROM alembic_version") == PREVIOUS
    assert sql("SELECT message_id FROM emails") == "keep"
    command.upgrade(config, REVISION)
    assert sql("SELECT version_num FROM alembic_version") == REVISION
    assert sql("SELECT count(*) FROM email_reader_headers") == "0"
    assert sql("SELECT message_id FROM emails") == "keep"


def test_sqlite_revision_roundtrip(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "migration.db"
    monkeypatch.setattr(settings, "database_use_postgres", False)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{path.as_posix()}")

    def sql(statement):
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            result = connection.execute(statement).fetchone()
            return str(result[0]) if result else ""

    migration_roundtrip(sql)


@pytest.mark.skipif(os.environ.get("TEST_READER_POSTGRES") != "1", reason="requires local Docker postgres:16-alpine")
def test_disposable_postgres_revision_roundtrip(monkeypatch):
    def docker(*args, stdin=None):
        return subprocess.run(["docker", *args], input=stdin, check=True, capture_output=True,
                              text=True, timeout=60).stdout.strip()

    password = secrets.token_hex(16)
    container = docker("run", "-d", "--pull=never", "--publish", "127.0.0.1::5432",
                       "--tmpfs", "/var/lib/postgresql/data", "-e", f"POSTGRES_PASSWORD={password}",
                       "postgres:16-alpine")
    try:
        port = docker("port", container, "5432/tcp").removeprefix("127.0.0.1:")
        monkeypatch.setattr(settings, "database_use_postgres", False)
        monkeypatch.setattr(settings, "database_url",
                            f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{int(port)}/postgres")

        def sql(statement):
            return docker("exec", "-i", container, "psql", "-U", "postgres", "-Atq", "-v",
                          "ON_ERROR_STOP=1", stdin=statement)

        for attempt in range(60):
            try:
                docker("exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
                break
            except subprocess.CalledProcessError:
                if attempt == 59:
                    raise
                time.sleep(0.5)
        migration_roundtrip(sql)
    finally:
        docker("rm", "-fv", container)
