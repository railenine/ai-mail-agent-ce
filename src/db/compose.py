"""Owner-scoped compose drafts and durable delivery receipts."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, JSON, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.draft_attachments import ComposeDraftFile

from src.db.models import Base


class ComposeDraft(Base):
    __tablename__ = "compose_drafts"
    __table_args__ = (
        UniqueConstraint("owner", "active_key", "mode", name="uq_compose_active_source_mode"),
        Index("ix_compose_queue", "owner", "status", "scheduled_at", "id"),
        Index("ix_compose_drafts_owner_mode_updated", "owner", "mode", "updated_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), index=True)
    # NULL releases the source for a new draft after delivery. A stale browser
    # still addresses the old ID and can only obtain its delivery receipt.
    lookup_key: Mapped[str] = mapped_column(String(64))
    active_key: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[dict] = mapped_column(JSON)
    source_archive_id: Mapped[int | None] = mapped_column(ForeignKey("emails.id", ondelete="SET NULL"))
    mode: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    to: Mapped[list] = mapped_column(JSON)
    cc: Mapped[list] = mapped_column(JSON)
    bcc: Mapped[list] = mapped_column(JSON)
    wait_email: Mapped[str | None] = mapped_column(String(320))
    wait_date: Mapped[date | None] = mapped_column(Date)
    wait_timezone: Mapped[str | None] = mapped_column(String(80))
    subject: Mapped[str] = mapped_column(String(1000))
    body: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str | None] = mapped_column(Text)
    attachments: Mapped[list] = mapped_column(JSON)
    attachment_ids: Mapped[list] = mapped_column(JSON)
    uploads: Mapped[list[ComposeDraftFile]] = relationship(
        lazy="selectin", order_by=ComposeDraftFile.position, passive_deletes=True, cascade="all, delete-orphan",
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    message_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str | None] = mapped_column(String(80))
    delivery_identity: Mapped[str | None] = mapped_column(String(64))
    # Frozen at enqueue, kept through a possible Sent retry. Metadata reads never load it.
    outgoing: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    sent_folder: Mapped[str | None] = mapped_column(String(1024))
    error: Mapped[str | None] = mapped_column(String(64))
