from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, false, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.models import Base, Email


class LiveMailMark(Base):
    """Local marks on a live UID before the archive worker imports it."""
    __tablename__ = "live_mail_marks"

    account: Mapped[str] = mapped_column(String(64), primary_key=True)
    folder: Mapped[str] = mapped_column(String(1024), primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    is_important: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    follow_up: Mapped[str | None] = mapped_column(String(16))
    flagged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    flag_version: Mapped[str | None] = mapped_column(String(32))
    subject: Mapped[str] = mapped_column(String(500))
    sender: Mapped[str] = mapped_column(String(255))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    unread: Mapped[bool] = mapped_column(Boolean)


class EmailMailbox(Base):
    """A read-only IMAP location for an archived message."""

    __tablename__ = "email_mailboxes"
    __table_args__ = (UniqueConstraint("folder", "uid_validity", "uid", name="uq_email_mailbox"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id", ondelete="CASCADE"), index=True)
    folder: Mapped[str] = mapped_column(String(1024), index=True)
    uid: Mapped[int] = mapped_column(BigInteger)
    uid_validity: Mapped[int] = mapped_column(BigInteger)
    is_read: Mapped[bool] = mapped_column(default=False, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    email: Mapped[Email] = relationship("Email")


class ArchivedFolderMembership(Base):
    """Folder retained in the archive independently of its live IMAP location."""

    __tablename__ = "archived_folder_memberships"

    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id", ondelete="CASCADE"), primary_key=True)
    folder: Mapped[str] = mapped_column(String(1024), primary_key=True, index=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Last complete scan: NULL = detached, 0 = multiple live UIDs, otherwise UIDVALIDITY.
    last_live_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class ArchiveExclusion(Base):
    """Content fingerprints deliberately removed from this account's archive."""
    __tablename__ = "archive_exclusions"

    account: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(71), primary_key=True)


class ExcludedMailbox(Base):
    """Live UID and flags for coverage only. No local message or content."""
    __tablename__ = "excluded_mailboxes"

    account: Mapped[str] = mapped_column(String(64), primary_key=True)
    folder: Mapped[str] = mapped_column(String(1024), primary_key=True)
    uid_validity: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    uid: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ArchiveCleanup(Base):
    """File removal committed atomically with the database deletion."""
    __tablename__ = "archive_cleanup"

    email_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    digest: Mapped[str | None] = mapped_column(String(64))


class PhysicalArchiveFolder(Base):
    """A user-created destination that exists independently of IMAP and message counts."""

    __tablename__ = "archive_physical_folders"

    path: Mapped[str] = mapped_column(String(1024), primary_key=True)
    delimiter: Mapped[str] = mapped_column(String(1), nullable=False)
    folder_conflict: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class MessageTrashItem(Base):
    """Short-lived owner confirmation and per-storage receipts, independent of the UI session."""

    __tablename__ = "message_trash_items"

    token: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    expires: Mapped[int] = mapped_column(BigInteger, index=True)
    archive_id: Mapped[int | None] = mapped_column(ForeignKey("emails.id", ondelete="SET NULL"))
    location: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    archive_done: Mapped[bool] = mapped_column(Boolean, default=False)
    imap_status: Mapped[str] = mapped_column(String(10), default="pending")


class AgentFolder(Base):
    """A saved filter over the archive. It never moves or changes messages."""

    __tablename__ = "agent_folders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    match: Mapped[str] = mapped_column(String(3), default="any", nullable=False)
    filters: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    create_in_imap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("agent_folders.id", ondelete="CASCADE"), index=True, nullable=True)
    flatten_threads: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class FolderThreadSetting(Base):
    """Thread presentation, independent of a saved folder's membership filter."""
    __tablename__ = "folder_thread_settings"

    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str | None] = mapped_column(String(1024))
    agent_folder_id: Mapped[int | None] = mapped_column(ForeignKey("agent_folders.id", ondelete="CASCADE"), index=True)
    mode: Mapped[str] = mapped_column(String(10), nullable=False)
    rules: Mapped[list] = mapped_column(JSON, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class ImapFilingConfig(Base):
    """Owner-approved rules and verified destination identities for one IMAP account."""
    __tablename__ = "imap_filing_configs"

    account: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    rules: Mapped[list] = mapped_column(JSON, nullable=False)
    destination_epochs: Mapped[dict] = mapped_column(JSON, nullable=False)
    next_after_folder: Mapped[str | None] = mapped_column(String(1024))
    last_error: Mapped[str | None] = mapped_column(String(64))
    last_error_folder: Mapped[str | None] = mapped_column(String(1024))
    last_error_uid: Mapped[int | None] = mapped_column(BigInteger)


class ImapFilingCursor(Base):
    __tablename__ = "imap_filing_cursors"

    account: Mapped[str] = mapped_column(ForeignKey("imap_filing_configs.account", ondelete="CASCADE"), primary_key=True)
    source_folder: Mapped[str] = mapped_column(String(1024), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    uid_validity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_uid: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ImapFilingReceipt(Base):
    """Prevent replays after a confirmed or uncertain move, even if its UID changes."""
    __tablename__ = "imap_filing_receipts"
    __table_args__ = (Index("ix_imap_filing_receipts_state", "account", "state", "revision"),)

    account: Mapped[str] = mapped_column(ForeignKey("imap_filing_configs.account", ondelete="CASCADE"), primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="confirmed", server_default="confirmed")
    source_folder: Mapped[str | None] = mapped_column(String(1024))
    source_uid: Mapped[int | None] = mapped_column(BigInteger)
