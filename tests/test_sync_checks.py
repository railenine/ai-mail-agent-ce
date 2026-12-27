import asyncio
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.api import mail_settings, panel_login
from src.config import settings
from src.mail import archive, archive_workspace, sync_checks, sync_preferences
from src.mail.archive_guard import ScanConflict
from src.mail.sync_checks import SyncChecks
from src.main import app
from test_archive_first_workspace import FixtureMailbox
from test_folder_threading import panel  # noqa: F401

CHECK = "settings/sync/check"


@pytest.fixture
def checks(monkeypatch):
    checks = SyncChecks()
    monkeypatch.setattr(app.state, "sync_checks", checks, raising=False)
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(archive, "_MIN_SCAN_PAUSE", 0)
    status = dict(archive.archive_status, state="starting", last_scan_at=None, errors=0)
    monkeypatch.setattr(archive, "archive_status", status)
    monkeypatch.setattr(mail_settings, "archive_status", status)
    monkeypatch.setattr(archive, "workspace_archive", archive_workspace.WorkspaceArchive())
    monkeypatch.setattr(archive, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=6 * 1024**3)))
    return checks


async def receipt(http, id, expected):
    async with asyncio.timeout(5):
        while True:
            response = await http.get(f"{CHECK}/{id}")
            assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
            result = response.json()
            if result["state"] == expected:
                return result
            assert result["state"] in {"queued", "running"}, result
            await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_auth_disabled_and_expired_receipts(panel, checks, monkeypatch):
    http, _ = panel
    with monkeypatch.context() as context:
        context.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
        assert (await http.post(CHECK)).status_code == 401
        assert (await http.get(CHECK + "/missing")).status_code == 401
        context.setattr(panel_login, "check_credentials", AsyncMock(return_value=True))
        assert (await http.post(CHECK, auth=("owner", "basic"))).status_code == 403
    assert (await http.post(CHECK, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
    assert (await http.get(CHECK + "/missing")).status_code == 404
    for imap, sync, reason in [(False, False, "imap_disabled"), (True, False, "sync_disabled"),
                               (True, True, "worker_unavailable")]:
        monkeypatch.setattr(settings, "imap_enabled", imap)
        monkeypatch.setattr(settings, "mail_sync_on_start", sync)
        response = await http.post(CHECK)
        assert response.status_code == 200
        result = response.json()
        assert result["reason"] == reason and result["started_at"] is None
        assert result["finished_at"] and result["last_success_at"] is None
        assert await receipt(http, result["id"], "skipped") == result
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "other@example.test")
        assert (await http.get(CHECK + "/" + result["id"])).status_code == 404
    for _ in range(32):
        checks.request()
    assert (await http.get(CHECK + "/" + result["id"])).status_code == 404


@pytest.mark.asyncio
async def test_check_runs_one_real_archive_pass_joins_scheduled_and_preserves_success(panel, checks, tmp_path, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(archive, "AsyncSessionLocal", sessions)
    sync_preferences.save_sync(tmp_path, sync_preferences.SyncPreferences(interval_seconds=120, reserve_gb=5))
    prefs = sync_preferences._path(tmp_path)
    saved = prefs.read_bytes()
    wake, start, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    changed = asyncio.Event()
    mail = FixtureMailbox()
    mail.add("INBOX", 1, "check-now", 0)
    mail.disconnect = AsyncMock()

    async def connect(**kwargs):
        await release.wait()

    mail.connect = AsyncMock(side_effect=connect)

    async def worker():
        await start.wait()
        await archive.archive_worker(mail, tmp_path, wake, settings_changed=changed, checks=checks)

    task = asyncio.create_task(worker())
    checks.attach(task, wake)
    try:
        initial = (await http.get("settings/sync")).json()
        assert initial["last_success_at"] is None and not wake.is_set()
        first, second = await asyncio.gather(http.post(CHECK), http.post(CHECK))
        assert first.status_code == second.status_code == 202
        assert first.json() == second.json() and first.json()["state"] == "queued"
        token = first.json()["id"]
        assert wake.is_set() and not changed.is_set()
        start.set()
        running = await receipt(http, token, "running")
        assert running["started_at"] and running["finished_at"] is None
        assert (await http.post(CHECK)).json() == running
        assert not wake.is_set()
        release.set()
        done = await receipt(http, token, "completed")
        assert done["finished_at"] == done["last_success_at"] and done["reason"] is None
        assert (await http.post(CHECK)).json() == done
        assert not wake.is_set() and mail.connect.await_count == 1
        assert mail.reads and archive.archive_status["state"] == "ready"
        snapshot = (await http.get("settings/sync")).json()
        assert snapshot["last_success_at"] == done["last_success_at"]
        assert snapshot["revision"] == initial["revision"] and prefs.read_bytes() == saved

        # A regular IMAP notification has already started another pass.
        release.clear()
        mail.failed = "Filed"
        wake.set()
        async with asyncio.timeout(3):
            while mail.connect.await_count < 2:
                await asyncio.sleep(.01)
        joined = (await http.post(CHECK)).json()
        assert joined["state"] == "running" and joined["id"] != token
        assert not wake.is_set()
        release.set()
        failed = await receipt(http, joined["id"], "error")
        assert failed["reason"] == "imap_unavailable" and failed["finished_at"]
        assert failed["last_success_at"] == done["last_success_at"]
        assert (await http.get("settings/sync")).json()["last_scan_at"] == snapshot["last_scan_at"]
        assert mail.connect.await_count == mail.disconnect.await_count == 2
        assert not changed.is_set() and prefs.read_bytes() == saved
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_manual_scans_keep_cadence_and_cover_overlapping_ticks(panel, checks, tmp_path, monkeypatch):
    _, sessions = panel
    clock = 0
    starts = []
    wake = asyncio.Event()

    async def scan(*args):
        starts.append(clock)
        if len(starts) == 5:
            raise asyncio.CancelledError
        archive.archive_status["state"] = "ready"

    async def sleep(seconds):
        nonlocal clock
        clock += seconds

    async def wait_for(awaitable, timeout):
        nonlocal clock
        if len(starts) in (1, 3):
            clock = 12 if len(starts) == 1 else 59
            assert checks.request()["state"] == "queued"
            return await awaitable
        awaitable.close()
        await sleep(timeout)
        raise TimeoutError

    monkeypatch.setattr(archive, "_MIN_SCAN_PAUSE", 2)
    monkeypatch.setattr(archive, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock), sleep=sleep, wait_for=wait_for,
    ))
    monkeypatch.setattr(sync_checks, "monotonic", lambda: clock)
    monkeypatch.setattr(archive, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(archive, "sync_imap_archive", scan)
    worker = asyncio.create_task(archive.archive_worker(AsyncMock(), tmp_path, wake, checks=checks))
    checks.attach(worker, wake)
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert starts == [0, 12, 30, 59, 90]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, state, reason", [
    ("connect", "error", "imap_unavailable"), ("disk", "skipped", "low_space"),
    ("write", "error", "low_space"), ("settings", "error", "settings_unavailable"),
    ("busy", "error", "incomplete"), ("cancel", "error", "interrupted"),
])
async def test_check_failure_and_interruption(panel, checks, monkeypatch, tmp_path, failure, state, reason):
    http, sessions = panel
    monkeypatch.setattr(archive, "AsyncSessionLocal", sessions)
    wake = asyncio.Event()
    mail = FixtureMailbox()
    mail.connect, mail.disconnect = AsyncMock(), AsyncMock()
    if failure == "connect":
        mail.connect.side_effect = RuntimeError("PRIVATE")
    elif failure == "disk":
        sync_preferences.save_sync(tmp_path, sync_preferences.SyncPreferences(reserve_gb=10))
    elif failure == "write":
        mail.add("INBOX", 1, "oversize", 0)

        def no_space(*args):
            raise OSError(errno.ENOSPC, "PRIVATE")

        monkeypatch.setattr(archive, "_save_original", no_space)
    elif failure == "settings":
        sync_preferences._path(tmp_path).write_bytes(b"PRIVATE")
    elif failure == "busy":
        archive.archive_status["state"] = "ready"
        monkeypatch.setattr(archive, "_sync_imap_archive", AsyncMock(side_effect=ScanConflict))
    elif failure == "cancel":
        async def hold(**kw):
            await asyncio.Event().wait()

        mail.connect.side_effect = hold
    task = asyncio.create_task(archive.archive_worker(mail, tmp_path, wake, checks=checks))
    checks.attach(task, wake)
    token = checks.request()["id"]
    try:
        if failure == "cancel":
            await receipt(http, token, "running")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        result = await receipt(http, token, state)
        assert result["reason"] == reason and "PRIVATE" not in repr(result)
        assert result["finished_at"] and result["last_success_at"] is None
        if failure in ("disk", "settings"):
            mail.connect.assert_not_awaited()
        if failure == "busy":
            assert archive._sync_imap_archive.await_count == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
