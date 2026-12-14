"""Original display headers captured for a newly monitored email."""

from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models import Base


class EmailReaderHeaders(Base):
    __tablename__ = "email_reader_headers"

    email_id: Mapped[int] = mapped_column(
        ForeignKey("emails.id", ondelete="CASCADE"), primary_key=True, autoincrement=False,
    )
    subject: Mapped[str | None] = mapped_column(Text)
    original_sha256: Mapped[str | None] = mapped_column(String(64))
    to_addresses: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    cc_addresses: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
