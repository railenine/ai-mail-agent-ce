"""Revocable owner browser sessions. Only keyed digests are stored."""
from sqlalchemy import BigInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models import Base


class PanelSession(Base):
    __tablename__ = "panel_sessions"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

class PanelChallenge(Base):
    __tablename__ = "panel_challenges"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    target: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)


class PanelCounter(Base):
    __tablename__ = "panel_totp_counters"

    key_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_step: Mapped[int] = mapped_column(BigInteger, nullable=False)
    window_start: Mapped[int] = mapped_column(BigInteger, nullable=False)
    attempts: Mapped[int] = mapped_column(BigInteger, nullable=False)
