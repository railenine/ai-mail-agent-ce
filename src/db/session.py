"""Database session management with SQLAlchemy async_sessionmaker."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Optional

from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.config import settings
from src.db.models import Email


@event.listens_for(Email, "before_insert")
def assign_legacy_email_id(mapper, connection, email):
    """Keep purged IDs out of new links and drafts on pre-AUTOINCREMENT SQLite."""
    if email.id is not None or connection.dialect.name != "sqlite":
        return
    if connection.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='legacy_email_sequence'").scalar():
        email.id = connection.exec_driver_sql(
            "UPDATE legacy_email_sequence SET last_id=MAX(last_id,(SELECT COALESCE(MAX(id),0) FROM emails))+1 "
            "WHERE id=1 RETURNING last_id"
        ).scalar_one()


def get_engine(database_url: Optional[str] = None) -> AsyncEngine:
    """Create and return an async SQLAlchemy engine."""
    url = make_url(database_url) if database_url else settings.database_dsn
    is_sqlite = url.get_backend_name() == "sqlite"

    engine = create_async_engine(
        url,
        echo=settings.debug,
        hide_parameters=True,  # Even debug SQL logs must not disclose per-message headers.
        future=True,
        connect_args={"check_same_thread": False} if is_sqlite else {},
        pool_pre_ping=not is_sqlite,
    )
    if is_sqlite:
        @event.listens_for(engine.sync_engine, "connect")
        def register_casefold(connection, _):
            connection.execute("PRAGMA foreign_keys = ON")
            connection.create_function("unicode_casefold", 1, lambda value: value.casefold() if value else value)

    return engine


# Default global engine and sessionmaker
engine: AsyncEngine = get_engine()

AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency that provides an async database session for FastAPI endpoints."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for standalone scripts or background tasks."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def close_db_connection() -> None:
    """Dispose of the database engine connection pool."""
    await engine.dispose()
