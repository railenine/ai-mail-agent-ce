"""Uploaded files owned by a compose draft. Only load their bytes for delivery."""

from sqlalchemy import ForeignKey, Integer, LargeBinary, String
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models import Base


class ComposeDraftFile(Base):
    __tablename__ = "compose_draft_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("compose_drafts.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(Integer)
    payload: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)

    def summary(self):
        return {"id": self.id, "name": self.name, "size": self.size}
