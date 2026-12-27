"""SQLAlchemy database models for AI Mail Agent."""

from datetime import datetime
from typing import Any, List, Literal, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Index,
    JSON,
    String,
    Text,
    func,
    false,
    text,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)


class Base(DeclarativeBase):
    """Base declarative class for all models."""
    pass


class Thread(Base):
    """Represents an email thread / conversation."""

    __tablename__ = "threads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, index=True)
    subject: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    participants: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    first_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_message_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    message_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Relationships
    emails: Mapped[List["Email"]] = relationship(
        "Email",
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="Email.received_at",
    )

    def __repr__(self) -> str:
        return f"<Thread(id={self.id}, subject={self.subject!r}, message_count={self.message_count})>"


FollowUp = Literal["todo", "in_progress", "done"]


class Email(Base):
    """Represents an incoming or outgoing email message."""

    __tablename__ = "emails"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, index=True)
    message_id: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    thread_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("threads.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    subject: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    sender: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    recipients: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    body_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    body_html: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=func.now(),
        index=True,
    )
    # Kept for databases created before automatic classification was retired.
    classification: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True)
    importance: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, index=True)
    category: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True)
    is_classified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attachments_metadata: Mapped[Optional[List[Any]]] = mapped_column(JSON, default=list, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    is_important: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    __table_args__ = (Index("ix_emails_important", "id",
                            postgresql_where=text("is_important IS TRUE"), sqlite_where=text("is_important IS 1")),
                      Index("ix_emails_marks", "id",
                            postgresql_where=text("is_favorite IS TRUE OR follow_up IS NOT NULL"),
                            sqlite_where=text("is_favorite IS 1 OR follow_up IS NOT NULL")),
                      {"sqlite_autoincrement": True})
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    archive_trashed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    follow_up: Mapped[Optional[FollowUp]] = mapped_column(
        String(16), CheckConstraint("follow_up IN ('todo', 'in_progress', 'done')"), nullable=True,
    )
    flagged_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    flag_version: Mapped[Optional[str]] = mapped_column(String(32))
    imap_identifiers: Mapped[Optional[List[Any]]] = mapped_column(JSON, default=list, nullable=True)
    raw_archive_path: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)

    # Relationships
    thread: Mapped[Optional["Thread"]] = relationship("Thread", back_populates="emails")
    tasks: Mapped[List["Task"]] = relationship(
        "Task",
        back_populates="email",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Email(id={self.id}, message_id={self.message_id!r}, sender={self.sender!r}, subject={self.subject!r})>"


class Task(Base):
    """Represents an actionable task derived from an email."""

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, index=True)
    email_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("emails.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="pending", nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(20), default="medium", nullable=False)
    deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=func.now(),
        nullable=False,
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Relationships
    email: Mapped[Optional["Email"]] = relationship("Email", back_populates="tasks")

    def __repr__(self) -> str:
        return f"<Task(id={self.id}, title={self.title!r}, status={self.status!r}, priority={self.priority!r})>"
