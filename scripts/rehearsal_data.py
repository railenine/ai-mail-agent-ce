"""Synthetic data probe, piped into the disposable app container only."""
import asyncio
from datetime import datetime, timezone
from email.message import EmailMessage
from email.policy import SMTP
from hashlib import sha256
from pathlib import Path
import sys
import time

import httpx
from sqlalchemy import select, text

from src.config import settings
from src.db import AsyncSessionLocal, ArchivedFolderMembership, ComposeDraft, Email, Thread, engine
from src.db.draft_attachments import ComposeDraftFile

COUNT = 120
ROOT = Path("/app/mail-storage/rehearsal")
ATTACHMENT = bytes(range(256)) * 16


def eml(i):
    msg = EmailMessage()
    msg["From"] = "sender@example.test"
    msg["To"] = "reader@example.test"
    msg["Message-ID"] = f"<item-{i}@example.test>"
    msg["Subject"] = f"Поставка {i//5}"
    msg.set_content(f"Тестовое письмо {i}")
    return msg


async def seed(db):
    assert not await db.scalar(select(Email.id).limit(1))
    ROOT.mkdir()
    for i in range(COUNT):
        if i % 5 == 0:
            thread = Thread(subject=f"Поставка {i//5}", message_count=5)
            db.add(thread)
            await db.flush()
        msg = eml(i)
        path = ROOT / f"{i}.eml"
        path.write_bytes(msg.as_bytes(policy=SMTP))
        item = Email(message_id=str(msg["Message-ID"]), thread_id=thread.id, subject=str(msg["Subject"]),
                     sender=str(msg["From"]), recipients=[str(msg["To"])], body_text=msg.get_content(),
                     raw_archive_path=str(path), is_read=bool(i % 2), is_favorite=i % 3 == 0,
                     follow_up=("todo", "in_progress", "done", None)[i % 4],
                     archive_trashed_at=datetime.now(timezone.utc) if i >= 115 else None)
        db.add(item)
        await db.flush()
        for folder in (["INBOX", "Projects"] if i % 5 == 0 else ["INBOX" if i % 2 else "Sent"]):
            db.add(ArchivedFolderMembership(email_id=item.id, folder=folder, is_read=item.is_read))
        if i == 0:
            db.add(ComposeDraft(id="test-draft", owner="fixture", lookup_key="test", active_key="test",
                                source={}, source_archive_id=item.id, mode="reply", version=1, status="draft",
                                to=["sender@example.test"], cc=[], bcc=[], subject="Re: Поставка",
                                body="Тестовый черновик", attachments=[], attachment_ids=[],
                                updated_at=datetime.now(timezone.utc),
                                uploads=[ComposeDraftFile(id="file", position=0, name="demo.bin",
                                                          size=len(ATTACHMENT), payload=ATTACHMENT)]))
    await db.commit()


async def probe(action):
    assert settings.database_use_postgres and settings.postgres_host == "db"
    assert settings.postgres_db == "fixture" and not settings.imap_enabled
    assert settings.mail_storage_path in ("./mail-storage", "/app/mail-storage")
    assert not settings.hermes_background_learning_enabled
    url = "http://127.0.0.1:8000"
    with httpx.Client(base_url=url, trust_env=False, timeout=10) as panel:
        for i in range(30):
            try:
                assert panel.get("/health").status_code == 401
                break
            except httpx.ConnectError:
                time.sleep(1)
        login = panel.post("/login", headers={"Origin": url}, data={
            "username": settings.app_auth_username, "next": "/",
            "password": settings.app_auth_password.get_secret_value()})
        assert login.status_code == 303
        # Docker loopback is HTTP. Secure browser cookies are HTTPS-only in httpx.
        panel.auth = (settings.app_auth_username, settings.app_auth_password.get_secret_value())
        health = panel.get("/health").json()
        from src.main import app
        assert health.get("version", app.version) == app.version
        assert not health["monitor_running"] and not health["imap_connected"]
        async with AsyncSessionLocal() as db:
            if action == "seed":
                await seed(db)
            counts = dict(threads=24, emails=COUNT, archived_folder_memberships=144,
                          compose_drafts=1, compose_draft_files=1)
            revision = await db.scalar(text("SELECT version_num FROM alembic_version"))
            migrated = action == "upgraded" and sys.argv[2] == "yes"
            if sys.argv[2] == "yes":
                assert revision == ("b560a3cd12ff" if migrated else "a6c14239e8bd")
                for table in ("emails", "live_mail_marks"):
                    present = await db.scalar(text(
                        "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' "
                        f"AND table_name='{table}' AND column_name='is_important'"))
                    assert present == int(migrated)
                assert await db.scalar(text("SELECT to_regclass('public.ix_emails_important') IS NOT NULL")) == migrated
            fingerprint = sha256()
            for table, count in counts.items():
                projection = "(to_jsonb(t) - 'is_important')" if migrated and table == "emails" else "to_jsonb(t)"
                rows = (await db.scalars(text(
                    f"SELECT {projection}::text AS line FROM {table} AS t ORDER BY line"))).all()
                assert len(rows) == count, table
                for row in rows:
                    fingerprint.update(row.encode())
            assert await db.scalar(select(ComposeDraftFile.payload)) == ATTACHMENT
            for i in range(COUNT):
                data = (ROOT / f"{i}.eml").read_bytes()
                assert data == eml(i).as_bytes(policy=SMTP)
                fingerprint.update(data)
            if migrated:
                assert await db.scalar(text("SELECT count(*) FROM emails WHERE is_important IS FALSE")) == COUNT
                await db.execute(text("UPDATE emails SET is_important=true WHERE id=1"))
                await db.commit()
                assert await db.scalar(text("SELECT is_important FROM emails WHERE id=1"))
        assert panel.get("/api/emails/").json()["total"] == 115
        assert panel.get("/api/emails/1").json()["is_favorite"]
        assert panel.get("/api/emails/120").status_code == 404
        write = panel.post("/api/tasks/", headers={"Origin":url}, json={"title":"Probe "+action})
        write.raise_for_status()
        assert panel.get("/api/tasks/"+str(write.json()["id"])).json()["title"] == "Probe "+action
        print(f"{action} version={app.version} revision={revision} counts={counts} API read/write OK",
              file=sys.stderr)
        print(fingerprint.hexdigest())
    await engine.dispose()


asyncio.run(probe(sys.argv[1]))
