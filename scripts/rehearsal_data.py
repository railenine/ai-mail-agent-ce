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
from src.db.compose_signature import ComposeSignature
from src.db.draft_attachments import ComposeDraftFile

COUNT = 120
ROOT = Path("/app/mail-storage/rehearsal")
ATTACHMENT = bytes(range(256)) * 16
PRE_IMPORTANCE = "a6c14239e8bd"
IMPORTANCE = "b560a3cd12ff"
PLANNER = "e813ac50fd67"
CURRENT = "a6c881f20ed3"
DRAFT_FIELDS = ("wait_email", "wait_date", "wait_timezone", "scheduled_at", "timezone", "delivery_identity")


def eml(i):
    msg = EmailMessage()
    msg["From"] = "sender@example.test"
    msg["To"] = "reader@example.test"
    msg["Message-ID"] = f"<item-{i}@example.test>"
    msg["Subject"] = f"Поставка {i//5}"
    msg.set_content(f"Тестовое письмо {i}")
    return msg


async def seed(db, baseline):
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
    db.add(ComposeSignature(owner="fixture", text="Тестовая подпись", enabled=True, version=2))
    if baseline != PRE_IMPORTANCE:
        await db.execute(text("UPDATE emails SET is_important=true WHERE id=1"))
    await db.commit()


async def check_schema(db, revision):
    important = revision != PRE_IMPORTANCE
    planned = revision in (PLANNER, CURRENT)
    for table in ("emails", "live_mail_marks"):
        present = await db.scalar(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' "
            f"AND table_name='{table}' AND column_name='is_important'"))
        assert present == int(important), table
    assert await db.scalar(text("SELECT to_regclass('public.ix_emails_important') IS NOT NULL")) == important
    for name in ("mail_plans", "reply_waits", "compose_libraries", "ix_mail_plans_email_id",
                 "ix_reply_waits_owner", "ix_reply_waits_email_id", "ix_compose_queue"):
        assert await db.scalar(text(f"SELECT to_regclass('public.{name}') IS NOT NULL")) == planned, name
    fields = set(await db.scalars(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name='compose_drafts'")))
    assert fields.intersection(DRAFT_FIELDS) == (set(DRAFT_FIELDS) if planned else set())
    for name in ("chat_exchanges", "ix_chat_exchanges_owner_email_id"):
        assert await db.scalar(text(f"SELECT to_regclass('public.{name}') IS NOT NULL")) == (revision == CURRENT), name


async def exercise_planner(db):
    # These imports must stay local: the same probe runs in the previous release.
    from src.db import ComposeLibrary, MailPlan, ReplyWait

    draft = await db.get(ComposeDraft, "test-draft")
    assert draft.status == "draft" and all(getattr(draft, field) is None for field in DRAFT_FIELDS)
    when = datetime(2040, 1, 1, tzinfo=timezone.utc)
    # Exercise all new columns without enqueuing a send or changing old fields.
    draft.wait_email = "reader@example.test"
    draft.wait_date = when.date()
    draft.wait_timezone = draft.timezone = "UTC"
    draft.scheduled_at = when
    draft.delivery_identity = "fixture"
    db.add(MailPlan(owner="fixture", key="test", email_id=1, due_date=when.date(),
                    remind_at=when, timezone="UTC", muted=False, quiet_thread=False))
    db.add(ReplyWait(owner="fixture", message_id="<wait@example.test>", email_id=1,
                     recipient=draft.wait_email, remind_on=when.date(), timezone="UTC",
                     created_at=datetime.now(timezone.utc), cursor=COUNT))
    templates = [{"name": "Test", "text": "Test message"}]
    signatures = [{"name": "Test", "text": "Test signature"}]
    db.add(ComposeLibrary(owner="fixture", templates=templates, signatures=signatures, version=1))
    await db.commit()
    db.expire_all()
    draft = await db.get(ComposeDraft, "test-draft")
    assert tuple(getattr(draft, field) for field in DRAFT_FIELDS) == (
        "reader@example.test", when.date(), "UTC", when, "UTC", "fixture")
    assert (await db.get(MailPlan, ("fixture", "test"))).remind_at == when
    assert (await db.get(ReplyWait, "<wait@example.test>")).recipient == draft.wait_email
    library = await db.get(ComposeLibrary, "fixture")
    assert (library.templates, library.signatures) == (templates, signatures)


async def exercise_history(db):
    from src.api.mail_chat_history import HistoryPage, erase, page
    from src.db import ChatExchange

    assert not await db.scalar(select(ChatExchange.id).limit(1))
    for owner, email_id, label in (("fixture", 1, "thread"), ("fixture", None, "mailbox"), ("other", 1, "private")):
        db.add(ChatExchange(owner=owner, email_id=email_id, job_id=label,
                            context={"scope": "thread" if email_id else "mailbox", "instruction": label},
                            result={"text": f"Ответ {label}", "kind": "chat", "partial": False, "sources": []}))
    await db.commit()
    db.expire_all()
    thread = HistoryPage(scope="thread", email_id=1)
    mailbox = HistoryPage(scope="mailbox")

    async def replies(owner, scope):
        return [entry["result"]["text"] for entry in (await page(db, owner, scope))["items"]]

    assert await replies("fixture", thread) == ["Ответ thread"]
    assert await erase(db, "fixture", await thread.members(db)) == 1
    assert await replies("fixture", thread) == []
    assert await replies("fixture", mailbox) == ["Ответ mailbox"]
    assert await replies("other", thread) == ["Ответ private"]


async def exercise_catalog(db):
    """Run the real dialect-specific catalog queries against the upgraded fixture."""
    from unittest.mock import AsyncMock
    from src.api import file_library, mail_contacts, mail_projects

    try:
        # Matching metadata on visible and trashed rows. Roll back this fixture
        # so the downgrade must still reproduce the exact pre-upgrade snapshot.
        for uid in (1, 120):
            row = await db.get(Email, uid)
            row.attachments_metadata = [{"filename": "quote.xlsx", "size": 7}]
        await db.flush()
        request = AsyncMock()
        request.is_disconnected.return_value = False
        files = await file_library.library(file_library.LibraryQuery(kind="spreadsheet"), request, db)
        assert [(f["id"], f["part_id"]) for f in files["items"]] == [(1, 0)]
        assert not files["more"]
    finally:
        await db.rollback()

    contact = mail_contacts.Contact(email="sender@example.test")
    card = await mail_contacts.detail(contact, db)
    assert card["messages"] and all(m["id"] <= 115 for m in card["messages"])
    saved = mail_contacts.Update(email=contact.email, version=card["version"], company="Demo", role="", timezone="")
    await mail_contacts.save(saved, db)
    assert (await mail_contacts.detail(contact, db))["company"] == "Demo"
    project = await mail_projects.save(mail_projects.Save(name="Test project", add=1), db)
    detail = await mail_projects.project_detail(db, project["id"])
    assert 1 in detail["ids"] and not set(detail["ids"]).intersection(range(116, 121))


async def probe(action, baseline):
    assert action in ("seed", "upgraded", "rolled-back", "restored")
    assert baseline in (PRE_IMPORTANCE, IMPORTANCE, PLANNER, CURRENT)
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
            revision = (await db.scalars(text("SELECT version_num FROM alembic_version"))).one()
            assert revision == (CURRENT if action == "upgraded" else baseline)
            await check_schema(db, revision)
            if action == "seed":
                await seed(db, baseline)
                if baseline in (PLANNER, CURRENT):
                    await exercise_planner(db)
                if baseline == CURRENT:
                    await exercise_history(db)
            counts = dict(threads=24, emails=COUNT, archived_folder_memberships=144,
                          compose_drafts=1, compose_draft_files=1, compose_signatures=1)
            # Compare every original field, excluding only columns added during this upgrade.
            added = {}
            if baseline == CURRENT:
                counts["chat_exchanges"] = 2
            if baseline in (PLANNER, CURRENT):
                counts.update(mail_plans=1, reply_waits=1, compose_libraries=1)
            elif revision != baseline:
                added["compose_drafts"] = DRAFT_FIELDS
                if baseline == PRE_IMPORTANCE:
                    added["emails"] = ("is_important",)
            fingerprint = sha256()
            for table, count in counts.items():
                projection = "(to_jsonb(t)" + "".join(f" - '{key}'" for key in added.get(table, ())) + ")"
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
            if "emails" in added:
                assert await db.scalar(text("SELECT count(*) FROM emails WHERE is_important IS FALSE")) == COUNT
                await db.execute(text("UPDATE emails SET is_important=true WHERE id=1"))
                await db.commit()
            if revision != PRE_IMPORTANCE:
                assert await db.scalar(text("SELECT is_important FROM emails WHERE id=1"))
            if added:
                await exercise_planner(db)
            if revision != baseline:
                await exercise_history(db)
            if action == "upgraded":
                await exercise_catalog(db)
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


asyncio.run(probe(sys.argv[1], sys.argv[2]))
