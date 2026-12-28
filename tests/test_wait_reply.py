"""Delivery and wait reconciliation run against disposable mail, never a real IMAP account."""
import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.api import compose
from src.config import settings
from src.db import Email, ReplyWait
from src.mail import wait_reply
from src.mail.compose_service import prepare_outgoing
from src.mail.message_marks import change_flag, task_version
from src.mail.wait_reply import reconcile_waits
from test_compose_api import panel  # noqa: F401
from test_new_compose import new


def fields(**changes):
    data = dict(version=1, to=["other@example.test"], cc=["cc@example.test"], bcc=["bcc@example.test"],
                subject="Project", body="Text", wait_email="cc@example.test",
                wait_date=(datetime.now(UTC).date() + timedelta(days=3)).isoformat(),
                wait_timezone="Europe/Moscow")
    return {**data, **changes}


async def save(panel, **changes):
    draft = await new(panel)
    row = await panel.http.put(draft["id"], json=fields(**changes))
    assert row.status_code == 200
    return row.json()


async def sent(panel, **changes):
    draft = await save(panel, **changes)
    result = await panel.http.post(draft["id"] + "/send", json={"version": draft["version"]})
    assert result.status_code == 200, result.text
    return result.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"wait_email": None}, {"wait_date": None}, {"wait_email": "removed@example.test"},
    {"wait_date": "2021-01-01"}, {"wait_timezone": "not/a-zone"}, {"wait_timezone": "../UTC"},
    {"wait_timezone": "Etc"},
])
async def test_partial_or_stale_wait_is_saved_but_never_sent(panel, changes):
    draft = await save(panel, **changes)
    assert (await panel.http.get(draft["id"])).json() == draft
    for background in ("false", "true"):
        result = await panel.http.post(draft["id"] + "/send?background=" + background, json={"version": 2})
        assert result.status_code == 422
    panel.deliver.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_client_save_keeps_wait_and_explicit_null_clears(panel):
    draft = await save(panel)
    endpoint = draft["id"]
    request = dict(version=2, to=["other@example.test"], cc=["cc@example.test"], body="Updated", subject="Title")
    old_edit = (await panel.http.put(endpoint, json=request)).json()
    assert old_edit["wait_date"] == draft["wait_date"] and old_edit["wait_email"] == draft["wait_email"]
    cleared = (await panel.http.put(endpoint, json=dict(request, version=3, wait_date=None, wait_email=None,
                                                  wait_timezone=None))).json()
    assert not any(cleared[k] for k in ("wait_email", "wait_date", "wait_timezone"))
    assert (await panel.http.post(endpoint + "/send", json={"version": 4})).json()["status"] == "sent"
    async with panel.sessions() as db:
        assert await db.scalar(select(ReplyWait)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exc,status", [(compose.service.DeliveryRejected(), "draft"), (TimeoutError(), "unknown")])
async def test_never_creates_wait_without_smtp_confirmation(panel, exc, status):
    panel.deliver.side_effect = exc
    assert (await sent(panel))["status"] == status
    async with panel.sessions() as db:
        assert await db.scalar(select(ReplyWait)) is None


@pytest.mark.asyncio
async def test_sent_retry_cannot_duplicate_wait_or_leak_blind_recipient(panel, monkeypatch):
    monkeypatch.setattr(compose.service, "prepare_outgoing", prepare_outgoing)
    panel.copy.side_effect = [compose.service.CopyPending(), "Sent"]
    receipt = await sent(panel, wait_email="bcc@example.test")
    assert receipt["status"] == "copy_pending"
    raw, recipients = panel.deliver.await_args.args
    assert b"bcc@example.test" not in raw and "bcc@example.test" in recipients
    assert b"Europe/Moscow" not in raw and b"wait_email" not in raw
    async with panel.sessions() as db:
        wait = (await db.scalars(select(ReplyWait))).one()
        assert wait.recipient == "bcc@example.test" and wait.message_id == receipt["message_id"]
        assert wait.remind_on.isoformat() == receipt["wait_date"] and wait.email_id is None
    retry = await panel.http.post(receipt["id"] + "/retry-copy", json={"version": receipt["version"]})
    assert retry.json()["status"] == "sent"
    async with panel.sessions() as db:
        assert (await db.scalars(select(ReplyWait))).one().message_id == receipt["message_id"]
    panel.deliver.assert_awaited_once()


async def imported(db, root, sender, references, *, subject="Re: Project", extra=None, mid=None):
    msg = EmailMessage()
    msg["Message-ID"] = mid or f"<{uuid4()}@example.test>"
    msg["From"] = sender
    msg["Subject"] = subject
    for key, value in references.items():
        msg[key] = value
    for key, value in (extra or {}).items():
        msg[key] = value
    msg.set_content("Test")
    raw = msg.as_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    directory = root / digest[:2]
    directory.mkdir(exist_ok=True)
    file = directory / (digest + ".eml")
    file.write_bytes(raw)
    item = Email(message_id=str(msg["Message-ID"]), sender=sender, subject=subject, raw_archive_path=str(file),
                 imap_identifiers=" ".join(references.values()).split())
    db.add(item)
    await db.commit()
    return item


@pytest.mark.asyncio
async def test_only_selected_person_and_verified_reference_end_wait(panel, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    mid = (await sent(panel))["message_id"]
    who = "Participant <CC@EXAMPLE.TEST>"
    ref = {"In-Reply-To": mid}
    async with panel.sessions() as db:
        await imported(db, tmp_path, who, {})
        await imported(db, tmp_path, who, {"In-Reply-To": "<different@example.test>"})
        await imported(db, tmp_path, "cc@example.test <other@example.test>", ref)
        await imported(db, tmp_path, "other@example.test", ref)
        await imported(db, tmp_path, who, ref, extra={"Auto-Submitted": "auto-replied; owner-email=x"})
        await imported(db, tmp_path, who, ref, extra={"X-Autoreply": "yes"})
        await imported(db, tmp_path, who, ref, subject="Automatic reply: Project")
        await imported(db, tmp_path, who, ref, subject="Автоматический ответ: Project")
        forged = await imported(db, tmp_path, who, ref)
        Path(forged.raw_archive_path).write_bytes(b"modified")
        await reconcile_waits(db)
        original = await db.get(ReplyWait, mid)
        assert not original.ended_at and original.cursor == forged.id
        # A reply can arrive before the original Sent copy is imported.
        msg = await imported(db, tmp_path, who, {"References": f"<older@example.test> {mid}"}, subject="Changed")
        await reconcile_waits(db)
        await db.refresh(original)
        assert original.reply_id == msg.id and original.ended_at and original.email_id is None
        outgoing = await imported(db, tmp_path, "owner@example.test", {}, mid=mid)
        previous = task_version(outgoing)
        await reconcile_waits(db)
        await db.refresh(original)
        await db.refresh(outgoing)
        assert original.email_id == outgoing.id and outgoing.follow_up == "todo"
        assert outgoing.flagged_at and outgoing.flagged_at == outgoing.changed_at and outgoing.flag_version
        assert task_version(outgoing) != previous
        change_flag(outgoing, None)
        await db.commit()
        await reconcile_waits(db)
        await db.refresh(outgoing)
        assert outgoing.follow_up is None


@pytest.mark.asyncio
async def test_late_import_and_no_rescan_of_older_messages(panel, tmp_path, monkeypatch):
    mid = (await sent(panel))["message_id"]
    who = "cc@example.test"
    async with panel.sessions() as db:
        older = await imported(db, tmp_path, who, {"In-Reply-To": mid})
        path = older.raw_archive_path
        older.raw_archive_path = None
        other = await imported(db, tmp_path, "other@example.test", {"References": mid})
        calls = []
        parse = wait_reply._reply_headers

        def track(*args):
            calls.append(args[1])
            return parse(*args)

        monkeypatch.setattr(wait_reply, "_reply_headers", track)
        with monkeypatch.context() as mp:
            mp.setattr(settings, "app_auth_username", "other-owner")
            await reconcile_waits(db, storage_path=tmp_path)
            assert not calls
        await reconcile_waits(db, storage_path=tmp_path)
        await reconcile_waits(db, storage_path=tmp_path)
        assert calls == [other.raw_archive_path]
        older.raw_archive_path = path
        await db.commit()
        await reconcile_waits(db, storage_path=tmp_path, late_imports=[older.id])
        assert (await db.get(ReplyWait, mid)).reply_id == older.id
        assert calls == [other.raw_archive_path, path]


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", ["in_progress", None])
async def test_background_send_wait_and_racing_reconciliation(panel, tmp_path, manual):
    draft = await save(panel, wait_email="other@example.test")
    response = await panel.http.post(draft["id"] + "/send?background=true", json={"version": draft["version"]})
    assert response.status_code == 202
    if compose.delivery_tasks:
        await asyncio.wait_for(asyncio.gather(*tuple(compose.delivery_tasks.values())), 5)
    receipt = (await panel.http.get(draft["id"])).json()
    assert receipt["status"] == "sent"
    mid = receipt["message_id"]
    async with panel.sessions() as db:
        outgoing = await imported(db, tmp_path, "owner@example.test", {}, mid=mid)
        change_flag(outgoing, "todo")
        change_flag(outgoing, manual)
        reply = await imported(db, tmp_path, "other@example.test", {"In-Reply-To": mid})

    async def refresh():
        async with panel.sessions() as db:
            await reconcile_waits(db, storage_path=tmp_path)

    await asyncio.gather(refresh(), refresh())
    async with panel.sessions() as db:
        wait = (await db.scalars(select(ReplyWait))).one()
        assert wait.email_id == outgoing.id and wait.reply_id == reply.id
        assert (await db.get(Email, outgoing.id)).follow_up == manual


@pytest.mark.asyncio
async def test_archive_scan_reconciles_without_open_browser(panel, tmp_path, monkeypatch):
    from src.mail import archive
    from src.mail.archive_workspace import WorkspaceArchive
    from test_archive_first_workspace import FixtureMailbox

    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(archive, "archive_status", archive.archive_status.copy())
    catalog = WorkspaceArchive()
    monkeypatch.setattr(archive, "workspace_archive", catalog)
    monkeypatch.setattr(wait_reply, "workspace_archive", catalog)

    mid = (await sent(panel, to=["sender@example.test"], wait_email="sender@example.test"))["message_id"]
    local = mid[1:mid.index("@")]
    async with panel.sessions() as db:
        # The first scan has more messages than one reconciliation batch.
        for n in range(256):
            db.add(Email(message_id=f"<filler-{n}@example.test>", sender="other@example.test",
                         raw_archive_path=f"earlier-{n}.eml", subject="Other"))
        await db.commit()
    mail = FixtureMailbox()
    mail.add("Filed", 1, "sent", 0, own_name=local)
    mail.add("INBOX", 2, "reply", 1, refs=[local])
    async with panel.sessions() as db:
        await archive.sync_imap_archive(mail, db, tmp_path)
        assert (await db.get(ReplyWait, mid)).reply_id is None
        await archive.sync_imap_archive(mail, db, tmp_path)
        db.expire_all()
        wait = await db.get(ReplyWait, mid)
        assert (await db.get(Email, wait.reply_id)).message_id == "<reply@example.test>"
        assert (await db.get(Email, wait.email_id)).follow_up == "todo"
        assert archive.archive_status["state"] == "ready"
