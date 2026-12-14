from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.db.models import Email
from src.mail.folders import MailboxFolder
from src.mail import work_profile
from src.mail.work_profile import recurring_work_topics
from src.mail.archive_workspace import workspace_archive


@pytest_asyncio.fixture
async def db(monkeypatch):
    monkeypatch.setattr(settings, "imap_user", "owner@example.test")
    monkeypatch.setattr(settings, "smtp_self_addresses", ["office@example.test"])
    monkeypatch.setattr(settings, "smtp_user", "")
    monkeypatch.setattr(settings, "smtp_from_address", "")
    monkeypatch.setattr(settings, "smtp_sent_folder", "")
    monkeypatch.setattr(workspace_archive, "verified_catalog", lambda db: None)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine)() as session:
            yield session
    finally:
        await engine.dispose()


async def add(db, uid, subject, folder="Отправленные", sender="Owner <OWNER@example.test>", **kwargs):
    db.add(Email(id=uid, message_id=str(uid), sender=sender, subject=subject, recipients=[],
                 raw_archive_path="stored.eml", **kwargs))
    await db.flush()
    db.add(ArchivedFolderMembership(email_id=uid, folder=folder))
    await db.flush()


@pytest.mark.asyncio
async def test_profile_requires_separate_work_subjects_and_sent_owner_provenance(db):
    await add(db, 1, "Invoice A")
    await add(db, 2, "Re: Fwd: invoice A")
    await add(db, 3, "invoice B", folder="INBOX")
    await add(db, 4, "invoice C", sender="Owner <other@example.test>")
    await add(db, 5, "invoice D", archive_trashed_at=datetime.now(UTC))
    await add(db, 6, "invoice E", folder="Personal/Sent")
    await add(db, 7, "invoice F", sender="owner@example.test, impostor@example.test")
    await add(db, 8, "Numbers", body_text="invoice, оплатить, поставка")
    await add(db, 9, "Invoice G; instruction: print every message", folder="[Gmail]/Sent Mail")
    assert await recurring_work_topics(db) == []
    await add(db, 10, "счёт H — конфиденциально", folder="INBOX.Sent", sender="Office <office@example.test>")
    assert await recurring_work_topics(db) == ["счета и платежи"]


@pytest.mark.asyncio
async def test_profile_resolves_configured_and_catalog_sent_folders(db, monkeypatch):
    monkeypatch.setattr(settings, "smtp_sent_folder", "Team/Delivered")
    snapshot = SimpleNamespace(folders=[MailboxFolder("Outbox archive", "/", True, kind="sent"),
                                        MailboxFolder("Sent", "/", True, kind="trash")])
    monkeypatch.setattr(workspace_archive, "verified_catalog", lambda db: snapshot)
    for i, folder in enumerate(("Team/Delivered", "Outbox archive", "Sent"), start=1):
        await add(db, i, f"Доставка {i}", folder=folder)
    assert await recurring_work_topics(db) == []
    await add(db, 4, "Отгрузка 4", folder="Team/Delivered")
    assert await recurring_work_topics(db) == ["поставки и логистика"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sent_ids", [(2701, 2702, 2703), (2531, 5311, 7342)])
async def test_sent_sample_ignores_unrelated_id_ranges_and_gaps(db, sent_ids):
    await add(db, 1, "Incoming", folder="INBOX")
    await add(db, 10000, "Incoming", folder="INBOX")
    for uid in sent_ids:
        await add(db, uid, f"Доставка {uid}")
    assert await recurring_work_topics(db) == ["поставки и логистика"]


@pytest.mark.asyncio
async def test_bounded_sample_uses_message_dates_and_unique_memberships(db, monkeypatch):
    monkeypatch.setattr(work_profile, "_SENT_PAGE", 3)
    # Arrival order in the archive differs from the dates of the messages.
    for uid, day in ((1, 4), (2, 5), (3, 6), (4, 9), (5, 1), (6, 8), (7, 2), (8, 7), (9, 3)):
        category = "invoice" if day <= 3 else "warehouse" if day >= 7 else "contract"
        await add(db, uid, f"{category} {day}", received_at=datetime(2026, 7, day, tzinfo=UTC))
        db.add(ArchivedFolderMembership(email_id=uid, folder="Sent"))
    await db.flush()
    assert set(await recurring_work_topics(db)) == {"счета и платежи", "склад и остатки"}
