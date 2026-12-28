"""Authenticated discovery for clients. No mailbox, connection or update checks."""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from src import __version__
from src.api.compose import require_owner_session
from src.config import settings
from src.mail.compose_service import outgoing_configured

router = APIRouter(dependencies=[Depends(require_owner_session)])

# These are protocol identifiers, independent of configuration and release numbers.
FEATURES = (
    "compose.drafts", "compose.queue", "tasks.flags", "files.library", "hermes.chat",
    "hermes.documents.jobs.v1", "hermes.research.consent.v1", "updates",
    "tasks.flag_dates.v1", "imap.sync.check.v1", "hermes.tasks.jobs.v1",
    "hermes.documents.preview.v2", "hermes.sources.v1",
    "tasks.archive_follow_up.cas.v1", "sessions.devices.v1",
    "archive.sync.cursor.v1", "archive.sync.threads.v1",
)


class Capabilities(BaseModel):
    api_version: Literal[1] = 1
    server_version: str | None
    features: tuple[str, ...]
    outgoing_configured: bool
    imap_enabled: bool
    hermes_configured: bool


@router.get("/capabilities")
async def capabilities() -> Capabilities:
    """Report support and local configuration separately, never service availability."""
    return Capabilities(
        server_version=__version__,
        features=FEATURES,
        outgoing_configured=outgoing_configured(),
        imap_enabled=settings.imap_enabled,
        hermes_configured=bool(settings.hermes_api_url.strip() and settings.hermes_api_key.get_secret_value().strip()),
    )
