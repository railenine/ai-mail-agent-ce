from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import get_engine, init_db
from src.db.models import Email, Thread
from src.mail.monitor import EmailMonitor, message_date


def _is_now(value):
    return value.tzinfo is not None and abs(datetime.now(UTC) - value) < timedelta(seconds=5)


def test_date_with_timezone_normalized_to_utc():
    result = message_date({"date": "Mon, 23 Nov 2026 12:00:00 +0300"})
    assert result == datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    assert result.utcoffset() == timedelta(0)


def test_naive_date_treated_as_utc():
    result = message_date({"date": "Mon, 23 Nov 2026 12:00:00 -0000"})
    assert result == datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def test_missing_date_falls_back_to_now():
    assert _is_now(message_date({}))
    assert _is_now(message_date({"date": ""}))
    assert _is_now(message_date({"date": None}))


def test_garbage_date_falls_back_to_now():
    assert _is_now(message_date({"date": "not a date"}))


def test_far_future_date_is_clamped_to_now():
    assert _is_now(message_date({"date": "Fri, 01 Jan 2100 00:00:00 +0000"}))


def test_astimezone_overflow_falls_back_to_now():
    # Year 9999 with a negative offset overflows (year 10000) when converted to UTC.
    assert _is_now(message_date({"date": "Fri, 31 Dec 9999 23:00:00 -0500"}))


async def _setup(monkeypatch=None):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def _seed_thread(sessions, last_message_at):
    async with sessions() as session:
        thread = Thread(subject="Topic", participants=["a@example.test"], first_message_at=last_message_at,
                        last_message_at=last_message_at, message_count=1)
        session.add(thread)
        await session.flush()
        session.add(Email(message_id="<root@x>", thread_id=thread.id, subject="Topic", sender="a@example.test",
                          recipients=["me@example.test"], body_text="", body_html="",
                          received_at=last_message_at, is_read=False, is_archived=False,
                          attachments_metadata=[]))
        await session.commit()


@pytest.mark.asyncio
async def test_older_message_does_not_move_last_message_at_backward():
    engine, sessions = await _setup()
    newest = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    await _seed_thread(sessions, newest)
    monitor = EmailMonitor(Mock())

    async with sessions() as session:
        thread = await monitor._find_or_create_thread(
            session, "Re: Topic", "b@example.test", ["me@example.test"], parents=["<root@x>"],
            message_at=newest - timedelta(days=3),
        )
        await session.commit()
        assert thread.message_count == 2
    async with sessions() as session:
        stored = (await session.execute(select(Thread))).scalar_one()
    assert stored.last_message_at.replace(tzinfo=UTC) == newest
    await engine.dispose()


@pytest.mark.asyncio
async def test_newer_message_advances_last_message_at_with_naive_stored_value():
    engine, sessions = await _setup()
    await _seed_thread(sessions, datetime(2026, 11, 20, 12, 0, tzinfo=UTC))
    monitor = EmailMonitor(Mock())
    newer = datetime(2026, 11, 22, 8, 0, tzinfo=UTC)

    async with sessions() as session:
        # SQLite returns naive datetimes; the monitor must still compare them.
        loaded = (await session.execute(select(Thread))).scalar_one()
        assert loaded.last_message_at.tzinfo is None
        thread = await monitor._find_or_create_thread(
            session, "Re: Topic", "b@example.test", ["me@example.test"], parents=["<root@x>"], message_at=newer,
        )
        assert thread.last_message_at == newer
    await engine.dispose()


@pytest.mark.asyncio
async def test_new_thread_uses_message_date():
    engine, sessions = await _setup()
    monitor = EmailMonitor(Mock())
    when = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    async with sessions() as session:
        thread = await monitor._find_or_create_thread(
            session, "Brand new", "a@example.test", ["me@example.test"], message_at=when,
        )
        assert thread.first_message_at == when
        assert thread.last_message_at == when
    await engine.dispose()
