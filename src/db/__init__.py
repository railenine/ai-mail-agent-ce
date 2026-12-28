"""Database package initialization for AI Mail Agent."""

from typing import Optional

from sqlalchemy.ext.asyncio import AsyncEngine

from src.db.models import Base, Email, Task, Thread
from src.db.archive_changes import install_sqlite
from src.db.archive_models import AgentFolder, ArchivedFolderMembership, EmailMailbox
from src.db.compose import ComposeDraft
from src.db.followup import MailPlan, ReplyWait
from src.db.compose_signature import ComposeLibrary, ComposeSignature
from src.db.reader_models import EmailReaderHeaders
from src.db.panel_session import PanelSession
from src.db.chat_history import ChatExchange
from src.db.session import (
    AsyncSessionLocal,
    close_db_connection,
    engine,
    get_async_session,
    get_db,
    get_engine,
)


async def init_db(target_engine: Optional[AsyncEngine] = None) -> None:
    """Initialize the database by creating all defined tables.

    Useful for development, tests, or initial startup before Alembic migrations.
    """
    db_engine = target_engine or engine
    async with db_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "sqlite":
            # Local installations use create_all instead of Alembic.
            schema = await conn.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name='emails'")
            if "AUTOINCREMENT" not in schema.scalar_one().upper():
                # Old SQLite installations cannot add AUTOINCREMENT without
                # rebuilding the table and all inbound foreign keys.
                await conn.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS legacy_email_sequence (id INTEGER PRIMARY KEY, last_id INTEGER NOT NULL)"
                )
                await conn.exec_driver_sql(
                    "INSERT OR IGNORE INTO legacy_email_sequence VALUES (1, (SELECT COALESCE(MAX(id),0) FROM emails))"
                )
                await conn.exec_driver_sql(
                    "CREATE TRIGGER IF NOT EXISTS remember_email_id BEFORE DELETE ON emails BEGIN "
                    "UPDATE legacy_email_sequence SET last_id=MAX(last_id, OLD.id) WHERE id=1; END"
                )
            for table in ("emails", "live_mail_marks"):
                columns = {row[1] for row in await conn.exec_driver_sql(f"PRAGMA table_info({table})")}
                for name, kind in (("is_important", "BOOLEAN NOT NULL DEFAULT 0"),
                                   ("flagged_at", "DATETIME"), ("changed_at", "DATETIME"),
                                   ("flag_version", "VARCHAR(32)")):
                    if name not in columns:
                        await conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_emails_important ON emails (id) WHERE is_important IS 1"
            )
            columns = (await conn.exec_driver_sql("PRAGMA table_info(compose_drafts)")).all()
            if not any(row[1] == "body_html" for row in columns):
                await conn.exec_driver_sql("ALTER TABLE compose_drafts ADD COLUMN body_html TEXT")
            for name, kind in (("wait_email", "VARCHAR(320)"), ("wait_date", "DATE"), ("wait_timezone", "VARCHAR(80)")):
                if not any(row[1] == name for row in columns):
                    await conn.exec_driver_sql(f"ALTER TABLE compose_drafts ADD COLUMN {name} {kind}")
            for name, kind in (("scheduled_at", "DATETIME"), ("timezone", "VARCHAR(80)"),
                               ("delivery_identity", "VARCHAR(64)")):
                if not any(row[1] == name for row in columns):
                    await conn.exec_driver_sql(f"ALTER TABLE compose_drafts ADD COLUMN {name} {kind}")
            await conn.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_compose_queue ON compose_drafts (owner, status, scheduled_at, id)"
            )
            headers = (await conn.exec_driver_sql("PRAGMA table_info(email_reader_headers)")).all()
            if not any(row[1] == "original_sha256" for row in headers):
                await conn.exec_driver_sql("ALTER TABLE email_reader_headers ADD COLUMN original_sha256 VARCHAR(64)")
            await conn.exec_driver_sql(
                "UPDATE emails SET classification = NULL, category = NULL, importance = NULL, is_classified = false "
                "WHERE classification IS NOT NULL OR category IS NOT NULL OR importance IS NOT NULL OR is_classified"
            )
            await install_sqlite(conn)


__all__ = [
    "Base",
    "Email",
    "Thread",
    "Task",
    "engine",
    "AsyncSessionLocal",
    "get_db",
    "get_async_session",
    "get_engine",
    "close_db_connection",
    "init_db",
    "EmailMailbox",
    "EmailReaderHeaders",
    "PanelSession",
    "ChatExchange",
    "AgentFolder",
    "ComposeDraft",
    "ComposeLibrary",
    "ComposeSignature",
    "MailPlan",
    "ReplyWait",
    "ArchivedFolderMembership",
]
