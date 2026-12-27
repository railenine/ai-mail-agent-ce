"""Hermes task jobs use an isolated, bounded snapshot and explicit owner actions."""
import asyncio
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import select

from src.api import archive_assist, flag_tasks, mail_chat_jobs as jobs, panel_login
from src.api.task_assistant import SAMPLE
from src.config import settings
from src.db import ArchivedFolderMembership, ChatExchange, Email, EmailMailbox, MailPlan, ReplyWait
from src.db.models import Thread
from src.mail import archive, archive_workspace, monitor
from src.mail.archive_workspace import workspace_archive
from src.mail.message_marks import owner_key
from test_archive_first_workspace import FixtureMailbox
from test_flag_tasks import live
from test_folder_threading import panel  # noqa: F401

STAMP = datetime(2020, 1, 1, tzinfo=UTC)
SUBMIT = "flag-tasks/assistant/jobs"
COMPLETE = "flag-tasks/assistant/complete"


def message(i, status="todo", **kwargs):
    return Email(id=i, message_id=f"<{i}@example.test>", sender=kwargs.pop("sender", "sender@example.test"),
                 subject=f"Task {i}", body_text=f"EXCERPT-{i} " + "x" * 250 + "PRIVATE-TAIL",
                 received_at=STAMP + timedelta(days=i), follow_up=status, is_read=True, **kwargs)


def answer(*findings):
    return json.dumps({"text": "Test answer", "sources": list(findings)}), False


def finding(number=1, complete=False):
    return {"number": number, "reason": "Confirmed delivery", "complete": complete}


@pytest_asyncio.fixture
async def model(panel, monkeypatch):
    http, sessions = panel
    http.cookies.set(panel_login.COOKIE, "a" * 43)
    monkeypatch.setattr(jobs, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(settings, "hermes_api_url", "https://hermes.example.test")
    monkeypatch.setattr(settings, "smtp_from_address", "me@example.test")
    fake = AsyncMock(return_value=answer(finding()))
    monkeypatch.setattr(archive_assist, "complete", fake)
    try:
        yield fake
    finally:
        await jobs.close_jobs()


async def submit(http, preset):
    response = await http.post(SUBMIT, json={"preset": preset, "instruction": "Test instruction"})
    assert response.status_code == 202, response.text
    job = response.json()
    assert job["context"] == {"scope": "tasks", "preset": preset}
    assert "instruction" not in response.text and job["saved"] is None
    return job["id"]


async def finished(http, job_id, status="done"):
    task = jobs._jobs[UUID(job_id)].task
    if task:
        await asyncio.wait_for(task, 5)
    job = (await http.get(f"mail-chat/jobs/{job_id}")).json()
    assert job["status"] == status, job
    assert job["saved"] is None
    return job["result"]


def confirmation(job_id, result):
    proposal, = result["proposals"]
    assert proposal["reason"] == "Confirmed delivery"
    return dict(job_id=job_id, task_id=proposal["task_id"], version=proposal["version"], confirm=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("preset", "expected"), [
    ("summary", {1, 2}), ("attention", {1}), ("waiting", {2}), ("new_mail", {1}),
    ("priorities", {1, 2}), ("completion", {1, 2}),
])
async def test_exact_board_scope_and_incoming_only(panel, model, preset, expected):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add(Thread(id=1, subject="Work"))
        await db.flush()
        db.add_all([message(1, thread_id=1), message(2, "in_progress"), message(3, None, thread_id=1),
                    message(4, None, thread_id=1, sender="Me <me@example.test>"),
                    message(5, None, thread_id=1, archive_trashed_at=STAMP),
                    message(6, None), message(7, "done"), message(8, archive_trashed_at=STAMP)])
        await db.flush()
        db.add_all([EmailMailbox(email_id=1, folder="INBOX", uid_validity=9, uid=2, last_seen_at=STAMP),
                    live(2), live(3, account="other")])
        db.add(MailPlan(owner=owner_key(), key="archive-1", email_id=1, due_date=STAMP.date(), timezone="UTC"))
        for i, owner, ended_at in [(1, "other", None), (2, owner_key(), None), (1, owner_key(), STAMP)]:
            db.add(ReplyWait(owner=owner, message_id=f"<wait-{i}-{owner}@example.test>", email_id=i,
                             recipient="private@example.test", remind_on=STAMP.date().replace(year=2099),
                             created_at=STAMP, timezone="UTC", ended_at=ended_at))
    result = await finished(http, await submit(http, preset))
    assert result["active"] == 2 and result["matched"] == len(expected) and not result["partial"]
    assert result["proposals"] == []
    messages = model.await_args.args[0]
    assert [m["role"] for m in messages] == ["system", "user"]
    user = messages[1]["content"]
    documents = json.loads(user)["tasks"]
    assert {doc["subject"] for doc in documents} == {f"Task {i}" for i in expected}
    assert len(documents) == len(expected)
    assert "EXCERPT-3 " in user if preset in ("completion", "new_mail") else "EXCERPT-3 " not in user
    for token in ("PRIVATE-TAIL", "EXCERPT-4 ", "EXCERPT-5 ", "EXCERPT-6 ", "EXCERPT-7 ", "EXCERPT-8 ",
                  "private@example.test", "archive-1", "archive-2", "version", "history"):
        assert token not in user
    source, = result["sources"]
    assert source["subject"] == documents[0]["subject"]
    assert source["task_id"] == f"archive-{source['archive_id']}"
    assert source["new_email_id"] == (3 if preset in ("completion", "new_mail") else None)
    async with sessions() as db:
        assert await db.scalar(select(ChatExchange)) is None
        assert (await db.get(Email, 1)).follow_up == "todo"
        assert (await db.get(Email, 2)).follow_up == "in_progress"


@pytest.mark.asyncio
async def test_confirmation_session_exact_source_refusal_and_replay(panel, model):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add_all([message(1), message(2)])
    model.return_value = answer(finding(1, True), finding(2))
    job_id = await submit(http, "completion")
    result = await finished(http, job_id)
    request = confirmation(job_id, result)
    assert request["task_id"] == "archive-2"
    other = result["sources"][1]
    for invalid in [dict(request, confirm=False), dict(request, confirm=1), dict(request, tasks=["archive-1"]),
                    {k: v for k, v in request.items() if k != "confirm"}]:
        assert (await http.post(COMPLETE, json=invalid)).status_code == 422
    for invalid in [dict(request, version="0" * 32),
                    dict(request, task_id=other["task_id"], version=other["version"])]:
        assert (await http.post(COMPLETE, json=invalid)).status_code == 409
    assert (await http.post(COMPLETE, json=request, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    http.cookies.set(panel_login.COOKIE, "b" * 43)
    assert (await http.get(f"mail-chat/jobs/{job_id}")).status_code == 404
    assert (await http.post(COMPLETE, json=request)).status_code == 404
    http.cookies.set(panel_login.COOKIE, "a" * 43)
    async with sessions() as db:
        assert (await db.get(Email, 2)).follow_up == "todo"
    assert (await http.post(COMPLETE, json=request)).json() == {"task_id": "archive-2", "follow_up": "done"}
    assert (await http.post(COMPLETE, json=request)).status_code == 409
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == "todo"
        assert (await db.get(Email, 2)).follow_up == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["status", "remove", "trash", "delete"])
async def test_concurrent_change_while_model_thinks(panel, model, change):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add(message(1))
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*_, **kwargs):
        started.set()
        await release.wait()
        return answer(finding(1, True))

    model.side_effect = delayed
    job_id = await submit(http, "completion")
    await asyncio.wait_for(started.wait(), 3)
    if change in ("status", "remove"):
        for state in ("in_progress" if change == "status" else None, "todo"):
            response = await http.patch("https://localhost/api/emails/1/follow-up", json={"follow_up": state})
            assert response.status_code == 200
    else:
        async with sessions.begin() as db:
            row = await db.get(Email, 1)
            if change == "delete":
                await db.delete(row)
            else:
                row.archive_trashed_at = STAMP
    release.set()
    request = confirmation(job_id, await finished(http, job_id))
    assert (await http.post(COMPLETE, json=request)).status_code == 409
    async with sessions() as db:
        row = await db.get(Email, 1)
        assert row is None if change == "delete" else row.follow_up == "todo"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["delete", "trash", "body", "sender", "new_reply", "first_reply"])
async def test_reply_changed_after_suggestion_leaves_flag_active(panel, model, change):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add(Thread(id=1, subject="Work"))
        await db.flush()
        db.add(message(1, thread_id=1))
        if change != "first_reply":
            db.add(message(2, None, thread_id=1))
    model.return_value = answer(finding(1, True))
    job = await submit(http, "completion")
    result = await finished(http, job)
    source, = result["sources"]
    assert source["new_email_id"] == (None if change == "first_reply" else 2)
    async with sessions.begin() as db:
        if change in ("new_reply", "first_reply"):
            db.add(message(3, None, thread_id=1))
        else:
            row = await db.get(Email, 2)
            if change == "delete":
                await db.delete(row)
            elif change == "trash":
                row.archive_trashed_at = STAMP
            elif change == "body":
                row.body_text = "Not completed."
            else:
                row.sender = "another@example.test"
    response = await http.post(COMPLETE, json=confirmation(job, result))
    assert response.status_code == 409
    model.assert_awaited_once()
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == "todo"
        if change in ("delete", "trash"):
            # Also reject a disappearing reply between the recheck and the SQL write.
            assert not await flag_tasks.complete_if_current(db, dict(source, key=source["task_id"]), source["version"])


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [True, False], ids=["new-reply", "unrelated"])
async def test_confirmation_during_archive_scan(panel, model, monkeypatch, tmp_path, reply):
    http, sessions = panel
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(archive, "archive_status", archive.archive_status.copy())
    monkeypatch.setattr(archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=3 * 1024**3)))
    monkeypatch.setattr(workspace_archive, "pending_coverage", set())
    mail = FixtureMailbox()
    del mail.messages["Empty"]
    mail.add("INBOX", 17, "original", 1)

    async def scan():
        async with sessions() as db:
            await archive.sync_imap_archive(mail, db, tmp_path)

    await scan()
    published = workspace_archive.snapshot
    original_id = published.index.live_uids["INBOX"][17].id
    async with sessions.begin() as db:
        original = await db.get(Email, original_id)
        original.follow_up = "todo"
        # Keep the flag between the two synthetic arrival times regardless of today's date.
        original.changed_at = original.received_at + timedelta(hours=1)
    model.return_value = answer(finding(1, True))
    job = await submit(http, "completion")
    result = await finished(http, job)
    assert result["sources"][0]["new_email_id"] is None
    request = confirmation(job, result)
    assert request["task_id"] == f"archive-{original_id}"

    # INBOX commits before the scanner has finished examining the second folder.
    mail.add("INBOX", 18, "incoming", 2, refs=("original",) if reply else ())
    paused, resume = asyncio.Event(), asyncio.Event()
    examine = mail.examine_folder

    async def delayed(folder):
        if folder.path == "Filed":
            paused.set()
            await resume.wait()
        return await examine(folder)

    mail.examine_folder = delayed
    scanning = asyncio.create_task(scan())
    try:
        async with asyncio.timeout(5):
            await paused.wait()
            async with sessions() as db:
                incoming_id = await db.scalar(select(EmailMailbox.email_id).where(
                    EmailMailbox.folder == "INBOX", EmailMailbox.uid == 18))
                assert incoming_id is not None
            assert workspace_archive.pending_coverage == {"INBOX"}
            assert 18 not in published.index.live_uids["INBOX"]
            # The old one-message snapshot still fits. The two committed rows
            # do not, so confirmation must fail closed until verification works.
            with monkeypatch.context() as limited:
                limited.setattr(archive_workspace, "MAX_LOCATIONS", 1)
                assert (await http.post(COMPLETE, json=request)).status_code == 409
            assert workspace_archive.snapshot is published
            assert workspace_archive.pending_coverage == {"INBOX"}
            response = await http.post(COMPLETE, json=request)
            assert response.status_code == (409 if reply else 200), response.text
            assert workspace_archive.snapshot is published
            assert workspace_archive.pending_coverage == {"INBOX"}
            assert 18 not in published.index.live_uids["INBOX"]
            async with sessions() as db:
                assert (await db.get(Email, original_id)).follow_up == ("todo" if reply else "done")
    finally:
        resume.set()
        await asyncio.wait_for(scanning, 5)

    assert not workspace_archive.pending_coverage
    assert workspace_archive.snapshot.index.live_uids["INBOX"][18].id == incoming_id
    if reply:
        assert (await http.post(COMPLETE, json=request)).status_code == 409
        fresh = await finished(http, await submit(http, "completion"))
        assert fresh["sources"][0]["new_email_id"] == incoming_id
    async with sessions() as db:
        assert (await db.get(Email, original_id)).follow_up == ("todo" if reply else "done")


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "subject"), [(True, "Changed subject"), (True, ""), (False, "Unrelated")])
async def test_confirmation_after_idle_before_archiving(panel, model, monkeypatch, reply, subject):
    http, sessions = panel
    monkeypatch.setattr(monitor, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(workspace_archive, "pending_coverage", set())
    async with sessions.begin() as db:
        db.add(message(1, raw_archive_path="original.eml"))
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=1, folder="INBOX"))
    model.return_value = answer(finding(1, True))
    job = await submit(http, "completion")
    request = confirmation(job, await finished(http, job))

    # IDLE saves the incoming message before the archive worker assigns a UID.
    await monitor.EmailMonitor(None)._process_message({
        "message_id": "<idle@example.test>", "subject": subject,
        "sender": "other@example.test", "body_text": "Please wait.",
        "parents": ["<1@example.test>" if reply else "<different@example.test>"],
    })
    async with sessions() as db:
        incoming = (await db.scalars(select(Email).where(Email.message_id == "<idle@example.test>"))).one()
        assert incoming.raw_archive_path is None
        if not subject:
            assert incoming.thread_id is None
    assert not workspace_archive.pending_coverage
    assert (await http.post(COMPLETE, json=request)).status_code == (409 if reply else 200)
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == ("todo" if reply else "done")


@pytest.mark.asyncio
async def test_reply_confirmed_once_even_with_unrelated_arrival(panel, model):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add(Thread(id=1, subject="Work"))
        await db.flush()
        db.add_all([message(1, thread_id=1), message(2, None, thread_id=1)])
    model.return_value = answer(finding(1, True))
    job = await submit(http, "completion")
    request = confirmation(job, await finished(http, job))
    async with sessions.begin() as db:
        db.add(message(3))
    responses = await asyncio.gather(http.post(COMPLETE, json=request), http.post(COMPLETE, json=request))
    assert sorted(response.status_code for response in responses) == [200, 409]
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == "done"
        assert (await db.get(Email, 3)).follow_up == "todo"


@pytest.mark.asyncio
async def test_live_exact_source_and_single_confirmation(panel, model, monkeypatch):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add_all([live(7), live(8)])
    verify = AsyncMock()
    monkeypatch.setattr(flag_tasks, "_verify_pending", verify)
    model.return_value = answer(finding(1, True))
    job_id = await submit(http, "completion")
    result = await finished(http, job_id)
    source, = result["sources"]
    assert source["archive_id"] is None and source["task_id"].startswith("imap-")
    assert source["folder"] == "INBOX" and source["uid_validity"] == 9
    verify.assert_not_awaited()
    request = confirmation(job_id, result)
    assert (await http.post(COMPLETE, json=request)).status_code == 200
    verify.assert_awaited_once_with("INBOX", 9, source["uid"])
    assert (await http.post(COMPLETE, json=request)).status_code == 409
    tasks = (await http.get("flag-tasks")).json()["items"]
    assert [t["uid"] for t in tasks if t["follow_up"] == "done"] == [source["uid"]]


@pytest.mark.asyncio
async def test_empty_bounded_and_cancelled_job(panel, model):
    http, sessions = panel
    for extra in ({"history": []}, {"scope": "mailbox"}, {"email_id": 1}, {"instruction": "x" * 1601}):
        assert (await http.post(SUBMIT, json={"preset": "summary", **extra})).status_code == 422
    result = await finished(http, await submit(http, "summary"))
    assert not result["sources"] and not result["proposals"] and result["active"] == 0
    model.assert_not_awaited()
    async with sessions.begin() as db:
        db.add_all(message(i) for i in range(1, SAMPLE + 2))
    result = await finished(http, await submit(http, "summary"))
    assert result["partial"] and result["matched"] == SAMPLE + 1
    assert len(json.loads(model.await_args.args[0][1]["content"])["tasks"]) == SAMPLE
    started = asyncio.Event()

    async def block(*_, **kwargs):
        started.set()
        await asyncio.Event().wait()

    model.side_effect = block
    job_id = await submit(http, "completion")
    await asyncio.wait_for(started.wait(), 3)
    response = (await http.delete(f"mail-chat/jobs/{job_id}")).json()
    assert response["status"] == "cancelled" and response["result"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    answer(finding(2, True)), answer(finding(1, True), finding(1, True)),
    answer(dict(finding(1, True), task_id="archive-1")), answer(dict(finding(1, True), reason=" ")),
    answer(finding(1, True)), ("PRIVATE", False), (answer(finding())[0], True),
])
async def test_bad_evidence_and_unrequested_action_fail_closed(panel, model, invalid):
    http, sessions = panel
    async with sessions.begin() as db:
        db.add(message(1))
    model.return_value = invalid
    job_id = await submit(http, "summary" if invalid == answer(finding(1, True)) else "completion")
    assert await finished(http, job_id, status="error") is None
    assert "PRIVATE" not in (await http.get(f"mail-chat/jobs/{job_id}")).text
    async with sessions() as db:
        assert (await db.get(Email, 1)).follow_up == "todo"
