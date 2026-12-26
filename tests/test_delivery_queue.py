"""Durable delivery on disposable SQLite, with a real MIME builder and no external transport."""
import asyncio
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import compose, panel_login
from src.config import settings
from src.db import ComposeDraft, ReplyWait, get_engine
from src.mail import delivery_queue
from src.mail.compose_service import prepare_outgoing
from src.mail.delivery_queue import deliver_due
from test_compose_api import open_draft, panel  # noqa: F401
from test_wait_reply import save


pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def use_mime(panel, monkeypatch):
    # The shared fixture replaces preparation as well as transport. Restore
    # only preparation so that the persisted payload is a real mail message.
    monkeypatch.setattr(compose.service, "prepare_outgoing", prepare_outgoing)
    monkeypatch.setattr(settings, "smtp_host", "mail.example.test")
    monkeypatch.setattr(settings, "smtp_user", "owner@example.test")
    monkeypatch.setattr(settings, "smtp_port", 465)


def instant(value):
    stamp = datetime.fromisoformat(value)
    assert stamp.tzinfo is not None
    return stamp.astimezone(UTC)


def later(hours=1):
    return dict(scheduled_at=(datetime.now(UTC) + timedelta(hours=hours)).isoformat(), timezone="Europe/Moscow")


async def enqueue(panel, draft, **schedule):
    response = await panel.http.post(draft["id"] + "/queue", json={"version": draft["version"], **schedule})
    assert response.status_code == 202, response.text
    return response.json()


async def cancel(panel, queued):
    return await panel.http.post(queued["id"] + "/cancel", json={"version": queued["version"]})


async def listing(panel):
    response = await panel.http.get("queue")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    instant(response.json()["server_now"])
    return response.json()["items"]


async def force_due(panel, queued):
    # Advance only this database row, with the original browser still holding
    # its exact version. No sleeps, no changes to the process clock.
    async with panel.sessions() as db:
        row = await db.get(ComposeDraft, queued["id"])
        row.scheduled_at = datetime.now(UTC) - timedelta(seconds=2)
        await db.commit()


async def with_file(panel):
    draft = await save(panel, body="Message\n\nSecond line")
    upload = await panel.http.post(draft["id"] + "/files", params={"version": draft["version"]},
                                   headers={"Content-Type": "application/octet-stream", "X-File-Name": "part.bin"},
                                   content=b"\x00fixture\xff")
    assert upload.status_code == 200
    return {**draft, **upload.json()}


async def test_grace_cancel_locks_draft_and_restores_all_fields(panel):
    draft = await with_file(panel)
    queued = await enqueue(panel, draft)
    assert queued["status"] == "grace"
    delay = (instant(queued["scheduled_at"]) - instant(queued["server_now"])).total_seconds()
    assert 8 <= delay <= 10.1
    endpoint = draft["id"]
    status = (await panel.http.get(endpoint + "/status")).json()
    assert status["status"] == "grace" and instant(status["scheduled_at"]) == instant(queued["scheduled_at"])
    assert "body" not in status and "uploaded_files" not in status
    assert not await deliver_due(panel.sessions)
    legacy = await panel.http.post(endpoint + "/send?background=true", json={"version": draft["version"]})
    assert legacy.json()["status"] == "grace"
    version = queued["version"]
    assert (await panel.http.put(endpoint, json=dict(version=version, to=[], subject="", body=""))).status_code == 409
    assert (await panel.http.delete(endpoint, params={"version": version})).status_code == 409
    path = endpoint + "/files/" + draft["uploaded_files"][0]["id"]
    assert (await panel.http.delete(path, params={"version": version})).status_code == 409
    assert (await cancel(panel, draft)).status_code == 409
    response = await cancel(panel, queued)
    assert response.status_code == 200
    restored = response.json()
    assert restored["status"] == "draft" and restored["version"] > version
    assert not restored.get("scheduled_at") and not restored["message_id"]
    for field in ("to", "cc", "bcc", "subject", "body", "body_html", "uploaded_files",
                  "wait_email", "wait_date", "wait_timezone"):
        assert restored[field] == draft[field]
    async with panel.sessions() as db:
        assert await db.scalar(select(ReplyWait)) is None
        assert await db.scalar(select(ComposeDraft.outgoing)) is None
    assert not await listing(panel)
    next_send = await enqueue(panel, restored, **later())
    assert (await cancel(panel, queued)).status_code == 409
    assert (await cancel(panel, next_send)).status_code == 200
    panel.deliver.assert_not_awaited()


@pytest.mark.parametrize("delay", [5, 10, 15, 30, 60])
async def test_selected_delay_sets_the_server_deadline_and_allows_undo(panel, delay):
    draft = await save(panel)
    started = datetime.now(UTC)
    queued = await enqueue(panel, draft, delay_seconds=delay)
    assert queued["status"] == "grace"
    accepted = instant(queued["scheduled_at"]) - timedelta(seconds=delay)
    assert started <= accepted <= instant(queued["server_now"])
    assert not await deliver_due(panel.sessions)
    assert (await cancel(panel, queued)).status_code == 200
    panel.deliver.assert_not_awaited()


async def test_zero_delay_is_due_immediately_and_cannot_be_cancelled_or_duplicated(panel):
    draft = await with_file(panel)
    queued = await enqueue(panel, draft, delay_seconds=0)
    assert instant(queued["scheduled_at"]) <= instant(queued["server_now"])
    assert (await cancel(panel, queued)).status_code == 409
    assert await deliver_due(panel.sessions)
    assert not await deliver_due(panel.sessions)
    panel.deliver.assert_awaited_once()
    panel.copy.assert_awaited_once()
    assert not await listing(panel)


@pytest.mark.parametrize("delay", [None, False, True, "0", "10", 0.0, 5.0, -1, 1, 61])
async def test_invalid_delay_keeps_the_draft_out_of_the_queue(panel, delay):
    draft = await save(panel)
    response = await panel.http.post(draft["id"] + "/queue", json={"version": draft["version"], "delay_seconds": delay})
    assert response.status_code == 422
    assert (await panel.http.get(draft["id"])).json() == draft
    assert not await listing(panel)
    panel.deliver.assert_not_awaited()


async def test_restart_delivers_stored_mime_with_files_and_bcc_exactly_once(panel, monkeypatch):
    draft = await with_file(panel)
    # Simulate the draft being scheduled days before SMTP dispatch.
    with monkeypatch.context() as earlier:
        earlier.setattr(compose.service, "formatdate", lambda **kwargs: "Sat, 01 Jan 2000 01:00:00 GMT")
        queued = await enqueue(panel, draft, **later())
    async with panel.sessions() as db:
        assert await db.scalar(select(ReplyWait)) is None
        saved = await db.scalar(select(ComposeDraft.outgoing))
        assert BytesParser(policy=policy.default).parsebytes(saved)["Date"].datetime.year == 2000
    await force_due(panel, queued)
    assert (await cancel(panel, queued)).status_code == 409
    monkeypatch.setattr(compose.service, "prepare_outgoing", AsyncMock(side_effect=AssertionError("Already prepared")))
    # A new engine and session factory simulate a server restart. No client,
    # request or in-memory delivery task survives into the worker.
    engine = get_engine(str(panel.sessions.kw["bind"].url))
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
        wakeup = asyncio.Event()
        assert await deliver_due(sessions, archive_wakeup=wakeup)
        assert wakeup.is_set()
        assert not await deliver_due(sessions)
    finally:
        await engine.dispose()
    panel.deliver.assert_awaited_once()
    raw, recipients = panel.deliver.await_args.args
    assert set(recipients) == set(draft["to"] + draft["cc"] + draft["bcc"])
    assert panel.copy.await_args.args[2] == raw
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert not message["Bcc"] and abs((message["Date"].datetime - datetime.now(UTC)).total_seconds()) < 60
    assert raw.split(b"\r\n\r\n", 1)[1] == saved.split(b"\r\n\r\n", 1)[1]
    assert message["Message-ID"] == queued["message_id"]
    assert "Second line" in message.get_body(preferencelist=("plain",)).get_content()
    part, = message.iter_attachments()
    assert part.get_filename() == "part.bin" and part.get_payload(decode=True) == b"\x00fixture\xff"
    async with panel.sessions() as db:
        wait, = (await db.scalars(select(ReplyWait))).all()
        assert wait.recipient == draft["wait_email"] and wait.message_id == message["Message-ID"]
        assert await db.scalar(select(ComposeDraft.outgoing)) is None
    assert not await listing(panel)


async def test_concurrent_claim_and_late_cancel(panel):
    draft = await save(panel)
    responses = await asyncio.gather(*(
        panel.http.post(draft["id"] + "/queue", json={"version": draft["version"], **later()}) for _ in range(2)
    ))
    assert sorted(r.status_code for r in responses) == [202, 409]
    queued, = await listing(panel)
    await force_due(panel, queued)
    gate, entered = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        await gate.wait()

    panel.deliver.side_effect = hold
    claims = [asyncio.create_task(deliver_due(panel.sessions)) for _ in range(2)]
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert (await cancel(panel, queued)).status_code == 409
        # A long, still-running SMTP call must not expose manual recovery.
        async with panel.sessions() as db:
            row = await db.get(ComposeDraft, draft["id"])
            row.updated_at = datetime.now(UTC) - timedelta(minutes=10)
            await db.commit()
        sending, = await listing(panel)
        assert sending["status"] == "sending"
        assert (await cancel(panel, sending)).status_code == 409
        assert (await panel.http.post(draft["id"] + "/send", json={"version": draft["version"]})).json()["status"] == "sending"
    finally:
        gate.set()
        await asyncio.gather(*claims)
    panel.deliver.assert_awaited_once()
    panel.copy.assert_awaited_once()


async def test_order_and_private_queue(panel, monkeypatch):
    slow = await enqueue(panel, await save(panel), **later(5))
    fast = await enqueue(panel, await save(panel), **later(1))
    items = await listing(panel)
    assert [r["id"] for r in items] == [fast["id"], slow["id"]]
    for item in items:
        assert item["status"] == "scheduled" and item["timezone"] == "Europe/Moscow"
        assert not ({"body", "body_html", "bcc", "outgoing", "uploaded_files"} & item.keys())
    await force_due(panel, fast)
    with monkeypatch.context() as context:
        context.setattr(settings, "app_auth_username", "another-owner")
        assert not await listing(panel)
        assert not await deliver_due(panel.sessions)
        assert (await cancel(panel, slow)).status_code == 404
        assert (await panel.http.post(fast["id"] + "/queue", json={"version": fast["version"]})).status_code == 404
    with monkeypatch.context() as context:
        context.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
        assert (await panel.http.get("queue")).status_code == 401
        assert (await cancel(panel, slow)).status_code == 401
        assert (await panel.http.post(fast["id"] + "/queue", json={"version": fast["version"]})).status_code == 401
    panel.deliver.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"delay_seconds": 0},
    {"delay_seconds": 10},
    {"scheduled_at": None},
    {"timezone": None},
    {"scheduled_at": "2000-01-02T10:00:00Z"},
    {"scheduled_at": "2099-12-01T10:00:00"},
    {"timezone": "unknown/timezone"},
    {"timezone": "../UTC"},
    {"scheduled_at": "2099-12-01T10:00:00Z"},  # after B1 wait date
])
async def test_invalid_schedule_never_claims_draft(panel, change):
    draft = await save(panel)
    response = await panel.http.post(draft["id"] + "/queue", json={"version": draft["version"], **later(), **change})
    assert response.status_code == 422
    assert (await panel.http.get(draft["id"])).json() == draft
    assert not await listing(panel)
    panel.deliver.assert_not_awaited()


async def test_wait_date_compared_in_wait_zone(panel):
    tomorrow = datetime.now(UTC).date() + timedelta(days=1)
    draft = await save(panel, wait_date=tomorrow.isoformat(), wait_timezone="Asia/Shanghai")
    send = datetime.combine(tomorrow, datetime.min.time(), UTC)
    url = draft["id"] + "/queue"
    response = await panel.http.post(url, json=dict(version=draft["version"], timezone="UTC",
                                                    scheduled_at=(send + timedelta(hours=17)).isoformat()))
    assert response.status_code == 422  # 01:00 on the day after the reminder in Shanghai
    scheduled = await enqueue(panel, draft, scheduled_at=(send + timedelta(hours=14)).isoformat(), timezone="UTC")
    assert scheduled["status"] == "scheduled"


async def test_reply_uses_quoted_snapshot_after_original_disappears(panel, monkeypatch):
    draft = await open_draft(panel)
    edited = await panel.http.put(draft["id"], json=dict(version=draft["version"], to=draft["to"],
                                 subject=draft["subject"], cc=[], body="Thank you"))
    assert edited.status_code == 200
    source = EmailMessage()
    source["From"] = "source@example.test"
    source["Message-ID"] = "<original@example.test>"
    source["References"] = "<older@example.test>"
    source.set_content("Earlier question")
    original = AsyncMock(return_value=(source, "0" * 64))
    monkeypatch.setattr(compose.service, "_original", original)
    queued = await enqueue(panel, edited.json(), **later())
    original.side_effect = AssertionError("Original deleted")
    await force_due(panel, queued)
    assert await deliver_due(panel.sessions)
    original.assert_awaited_once()
    parsed = BytesParser(policy=policy.default).parsebytes(panel.deliver.await_args.args[0])
    assert parsed["In-Reply-To"] == source["Message-ID"]
    assert parsed["References"] == "<older@example.test> <original@example.test>"
    assert "> Earlier question" in parsed.get_body(preferencelist=("plain",)).get_content()


@pytest.mark.parametrize("key, value", [
    ("smtp_host", "mail2.example.test"),
    ("smtp_port", 2525),
    ("smtp_user", "changed@example.test"),
    ("smtp_from_address", "new@example.test"),
])
async def test_changed_smtp_identity_stops_before_transport(panel, monkeypatch, key, value):
    queued = await enqueue(panel, await save(panel), **later())
    await force_due(panel, queued)
    monkeypatch.setattr(settings, key, value)
    assert await deliver_due(panel.sessions)
    assert not await deliver_due(panel.sessions)
    item, = await listing(panel)
    assert (item["status"], item["error"]) == ("draft", "delivery_rejected")
    panel.deliver.assert_not_awaited()
    panel.copy.assert_not_awaited()


@pytest.mark.parametrize("exc, status, error", [
    (compose.service.DeliveryRejected(), "draft", "delivery_rejected"),
    (TimeoutError(), "unknown", "delivery_unknown"),
])
async def test_disabled_transport_or_ambiguous_smtp_never_retried(panel, exc, status, error):
    queued = await enqueue(panel, await with_file(panel))
    panel.deliver.side_effect = exc
    await force_due(panel, queued)
    assert await deliver_due(panel.sessions)
    assert not await deliver_due(panel.sessions)
    item, = await listing(panel)
    assert (item["id"], item["status"], item["error"]) == (queued["id"], status, error)
    assert (await cancel(panel, item)).status_code == 409
    draft = (await panel.http.get(item["id"])).json()
    assert draft["body"] == queued["body"] and draft["uploaded_files"] == queued["uploaded_files"]
    if status == "unknown":
        assert (await panel.http.post(item["id"] + "/queue", json={"version": item["version"]})).status_code == 409
    else:
        edited = await panel.http.put(item["id"], json=dict(version=item["version"], to=queued["to"],
                                     cc=[], bcc=[], subject="Revised", body="Reschedule manually"))
        assert edited.status_code == 200 and not edited.json()["error"]
        assert not await listing(panel)
    async with panel.sessions() as db:
        assert await db.scalar(select(ReplyWait)) is None
    panel.deliver.assert_awaited_once()
    panel.copy.assert_not_awaited()


async def test_crashed_worker_after_claim_requires_manual_resolution(panel):
    queued = await enqueue(panel, await save(panel), **later())
    await force_due(panel, queued)
    async with panel.sessions() as db:
        row = await db.get(ComposeDraft, queued["id"])
        row.status = "sending"
        row.version += 1
        row.updated_at = datetime.now(UTC) - timedelta(minutes=5)
        await db.commit()
    assert not await deliver_due(panel.sessions)
    item, = await listing(panel)
    assert item["status"] == "unknown" and item["error"] == "delivery_unknown"
    assert (await cancel(panel, item)).status_code == 409
    response = await panel.http.post(item["id"] + "/acknowledge-unknown", json={"version": item["version"]})
    assert response.status_code == 200 and not await listing(panel)
    panel.deliver.assert_not_awaited()


@pytest.mark.parametrize("uncertain", [False, True])
async def test_copy_only_retry_uses_the_accepted_payload_without_second_smtp(panel, uncertain):
    panel.copy.side_effect = [compose.service.CopyUnknown() if uncertain else compose.service.CopyPending(), "Sent"]
    queued = await enqueue(panel, await with_file(panel), **later())
    await force_due(panel, queued)
    assert await deliver_due(panel.sessions)
    assert not await deliver_due(panel.sessions)
    item, = await listing(panel)
    assert item["status"] == "copy_pending"
    async with panel.sessions() as db:
        wait, = (await db.scalars(select(ReplyWait))).all()
        assert wait.message_id == queued["message_id"]
    assert (await cancel(panel, item)).status_code == 409
    result = await panel.http.post(item["id"] + "/retry-copy", json={"version": item["version"]})
    assert result.json()["status"] == "sent" and not await listing(panel)
    first, second = panel.copy.await_args_list
    assert first.args[2] == second.args[2] == panel.deliver.await_args.args[0]
    assert second.kwargs["allow_append"] is (not uncertain)
    panel.deliver.assert_awaited_once()


async def test_null_schedule_never_falls_back_to_send_now(panel):
    draft = await save(panel)
    url = draft["id"] + "/queue"
    for extra in ({"scheduled_at": None}, {"timezone": "UTC"}):
        result = await panel.http.post(url, json={"version": draft["version"], **extra})
        assert result.status_code == 422
    assert (await panel.http.get(draft["id"])).json() == draft
    assert not await listing(panel)


async def test_worker_skips_broken_payload_and_continues_to_next_due_item(panel, monkeypatch):
    broken = await enqueue(panel, await save(panel), **later())
    good = await enqueue(panel, await save(panel), **later())
    async with panel.sessions() as db:
        row = await db.get(ComposeDraft, broken["id"])
        row.outgoing = None
        row.scheduled_at = datetime.now(UTC) - timedelta(minutes=10)
        await db.commit()
    await force_due(panel, good)
    finished = asyncio.Event()
    dispatched = []

    async def dispatch(*args):
        dispatched.append(await deliver_due(*args))
        if len(dispatched) >= 2:
            finished.set()
        return dispatched[-1]

    monkeypatch.setattr(delivery_queue, "deliver_due", dispatch)
    worker = asyncio.create_task(delivery_queue.delivery_worker(panel.sessions, asyncio.Event()))
    try:
        await asyncio.wait_for(finished.wait(), 5)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert dispatched == [True, True]
    problem, = await listing(panel)
    assert (problem["id"], problem["error"]) == (broken["id"], "prepare_failed")
    panel.deliver.assert_awaited_once()
    assert BytesParser(policy=policy.default).parsebytes(panel.deliver.await_args.args[0])["Message-ID"] == good["message_id"]
