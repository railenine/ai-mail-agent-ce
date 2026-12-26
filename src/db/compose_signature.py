from sqlalchemy import Boolean, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models import Base


class ComposeSignature(Base):
    __tablename__ = "compose_signatures"

    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean)
    version: Mapped[int] = mapped_column(Integer)


class ComposeLibrary(Base):
    __tablename__ = "compose_libraries"

    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    templates: Mapped[list[dict[str, str]]] = mapped_column(JSON)
    signatures: Mapped[list[dict[str, str]]] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer)
