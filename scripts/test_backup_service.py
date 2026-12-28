"""Exercise the local manager, schedule and interrupted captures without real mail."""
from datetime import datetime
import json
from unittest.mock import Mock

import pytest

import backup_restore
import backup_service as service
import backup_store as store
import backup_worker
import community_updater as updater
import server_manager as app
from test_backup_store import populate
from test_server_manager import api, manager, wait  # noqa: F401


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    root = tmp_path / "host"
    root.mkdir()
    target = service.Desktop(root)
    lib = target.home
    monkeypatch.setattr(backup_restore, "validate_settings", Mock())
    lib.control._layout = Mock()
    monkeypatch.setattr(service.host, "configuration", lambda _: {"COMPOSE_PROJECT_NAME": "local"})
    docker = Mock(installation="local")
    docker.live.return_value = ("app-cid", updater._helper_version(), "app-image")
    docker.check.return_value = "app-cid"
    docker.inspect.side_effect = lambda _, key: {
        "State.Health.Status": "healthy", "State.Status": "exited", "Image": "app-image"}[key]
    docker.identity.return_value = docker.installation
    docker.preflight.return_value = "db-cid"
    def snapshot(db, image, path):
        populate(path)
        (path / "checksums.json").unlink()
    docker.snapshot.side_effect = snapshot
    found = {"app": ("app-cid", "running", "healthy"), "db": ("db-cid", "running", "healthy")}
    lib.control._snapshot = Mock(return_value=({"state": "running", "setup": False}, docker, found, {}))
    lib.control._existing = Mock(return_value=({}, docker, found))
    return target


def invoke(desktop, action, fields=None, choice=None):
    desktop.perform(action, fields or {}, lambda _: choice, lambda _: None)
    return desktop.home.view(True, "installed")


def test_no_schedule_or_writes_by_default(desktop, monkeypatch):
    lib = desktop.home
    spawn = Mock()
    monkeypatch.setattr(service, "spawn", spawn)
    monkeypatch.setattr(service, "Library", lambda _: lib)
    for state in ["running", "stopped"]:
        view = desktop.decorate(dict(state=state, actions=[]), True)
        assert ("backup_now" in view["actions"]) == (state == "running")
        assert view["backups"]["frequency"] == "off"
    for extra in [dict(setup=True), dict(restored=True), dict(version="0.12.0")]:
        assert "backups" not in desktop.decorate(dict(state="running", actions=[], **extra), True)
    backup_worker.run(lib.root)
    spawn.assert_not_called()
    assert not lib.folder.exists()


@pytest.mark.parametrize("frequency,day,expected", [
    ("off", 0, None), ("daily", 0, (2026, 12, 29)),
    ("weekly", 0, (2027, 1, 4)), ("weekly", 6, (2027, 1, 3)),
])
def test_local_calendar(frequency, day, expected):
    now = datetime(2026, 12, 28, 9, 0).timestamp()  # Monday
    target = service.next_run(dict(frequency=frequency, day=day, time="09:00"), now)
    if expected:
        at = datetime.fromtimestamp(target)
        assert (at.year, at.month, at.day, at.hour, at.minute) == (*expected, 9, 0)
    else:
        assert target is None


@pytest.mark.parametrize("body", [
    dict(action="backup_pick", path="bogus"), dict(action="backup_export", path="bogus"),
    dict(action="backup_verify", id="../file"), dict(action="backup_verify", id=None),
    dict(action="backup_schedule", frequency="daily", day=True, time="03:10"),
    dict(action="backup_schedule", frequency="daily", day=0, time="24:00"),
    dict(action="backup_schedule", frequency="weekly", day=7, time="12:00"),
    dict(action="backup_schedule", frequency="minute", day=0, time="05:15"),
    dict(action="restore_pick", source="other"), dict(action="restore_confirm", token="0"*32, port=True),
    dict(action="restore_confirm", token="1"*31, port=8000), dict(action="backup_now", action2="stop"),
])
def test_no_arbitrary_paths_or_invalid_schedule(api, body):
    assert api[1](body=body)[0] == 400


def test_http_backup_needs_local_authorization(api, manager, desktop):
    _, call = api
    manager.backups = desktop
    manager.control.status.return_value = dict(state="running", actions=["stop"], setup=False, message="ok")
    call()
    assert "backup_now" in wait(manager)["actions"]
    for fields in [{"X-Manager-Token": ""}, {"Origin": "null"}]:
        assert call(body={"action": "backup_now"}, **fields)[0] == 403
    assert not desktop.home.folder.exists()
    assert call(body={"action": "backup_now"})[0] == 200
    view = wait(manager)
    row, = view["backups"]["items"]
    assert row["valid"] and row["checked"]
    assert "synthetic" not in json.dumps(view) and "backup.key" not in json.dumps(view)


def test_integrity_recheck_and_switch_storage(desktop, tmp_path):
    lib = desktop.home
    view = invoke(desktop, "backup_now")
    item, = view["items"]
    entry = {"id": item["id"]}
    path = lib.storage(lib.settings()) / item["id"] / "archive.tar"
    original = path.read_bytes()
    path.write_bytes(b"x" + original[1:])
    broken = invoke(desktop, "backup_verify", entry)
    assert desktop.error and not broken["items"][0]["valid"]
    path.write_bytes(original)
    assert invoke(desktop, "backup_verify", entry)["items"][0]["valid"] and not desktop.error
    invoke(desktop, "backup_pick", choice=lib.root)
    assert desktop.error
    assert invoke(desktop, "backup_pick", choice=tmp_path)["items"] == []
    disk = lib.storage(lib.settings())
    invoke(desktop, "backup_export", choice=disk / "private.key")
    assert desktop.error and not (disk / "private.key").exists()
    invoke(desktop, "backup_export", choice=tmp_path / "private.key")
    assert not desktop.error and store.read_key(tmp_path / "private.key") == store.key(lib.folder)
    disk.rename(tmp_path / "away")
    docker = lib.control._snapshot()[1]
    docker.snapshot.reset_mock()
    assert invoke(desktop, "backup_now")["error"] and desktop.message == service.DEST_ERROR
    docker.snapshot.assert_not_called()
    assert not disk.exists() and invoke(desktop, "backup_default")["items"][0]["id"] == item["id"]


@pytest.mark.parametrize("lose_config", [False, True])
def test_lost_key_not_silently_rotated(desktop, lose_config):
    invoke(desktop, "backup_now")
    lib = desktop.home
    secret = lib.folder / "backup.key"
    secret.unlink()
    if lose_config:
        lib.config.unlink()
    invoke(desktop, "backup_now")
    assert desktop.error and not secret.exists()


def test_mail_restarts_even_on_failed_capture(desktop):
    previous = invoke(desktop, "backup_now")["items"]
    docker = desktop.home.control._snapshot()[1]
    docker.run.reset_mock()
    docker.snapshot.side_effect = OSError("private details")
    after = invoke(desktop, "backup_now")
    docker.run.assert_called_once_with("start", "app-cid")
    assert desktop.error and desktop.message == service.COPY_ERROR and after["items"] == previous
    assert "private details" not in json.dumps(after) and not desktop.home.interrupted.exists()


def test_unsupported_settings_fail_before_stopping_mail(desktop):
    backup_restore.validate_settings.side_effect = updater.Stop("Nonstandard configuration")
    invoke(desktop, "backup_now")
    assert desktop.error and desktop.message == "Nonstandard configuration"
    desktop.home.control._snapshot()[1].snapshot.assert_not_called()


def test_hashing_large_files_starts_only_after_resume(desktop, monkeypatch):
    docker = desktop.home.control._snapshot()[1]
    original = store.checksums
    order = []
    docker.check.side_effect = lambda *_: order.append("healthy") or "app-cid"

    def checksums(path):
        order.append("hash")
        original(path)
    monkeypatch.setattr(store, "checksums", checksums)
    assert invoke(desktop, "backup_now")["items"][0]["valid"]
    assert order == ["healthy", "hash"]


def test_never_write_in_a_portable_copy(desktop, tmp_path):
    disk = tmp_path / "disk"
    disk.mkdir(mode=0o700)
    secret = store.key(updater.private(desktop.home.folder), create=True)
    with store.stage(disk) as stage:
        populate(stage)
        item = store.publish(stage, secret, updater._helper_version())
    target = disk / item["id"]
    invoke(desktop, "backup_pick", choice=target)
    assert desktop.error
    invoke(desktop, "backup_export", choice=target / "new.key")
    assert desktop.error and store.verify(target, secret)["valid"]


def test_selected_zip_checked_again_at_restore_confirmation(manager, monkeypatch):
    manager.request("status")
    wait(manager)
    monkeypatch.setattr(app, "pick", lambda _: "selected.zip")
    verify = Mock(side_effect=[None, ValueError("private diagnostic")])
    monkeypatch.setattr(app, "verify_copy", verify)
    manager.request("verify")
    assert wait(manager)["verified"]
    manager.backups.preview = (dict(token="b"*32),)
    manager.backups.perform = Mock()
    manager.request("restore_confirm", 8001, dict(port=8001, token="b"*32))
    result = wait(manager)
    assert verify.call_count == 2 and not result["verified"] and not manager.backups.preview
    assert "private diagnostic" not in str(result) and "restore_pick" not in result["actions"]
    assert "verify" in result["actions"]
    manager.backups.perform.assert_not_called()


def test_selected_existing_project_can_keep_previous_layout(desktop, monkeypatch):
    root = desktop.home.root
    for key in list(service.os.environ):
        if key.upper().startswith(("DOCKER_", "BUILDKIT_", "BUILDX_", "COMPOSE_", "APP_ENV_FILE", "APP_SETUP_KEY")):
            monkeypatch.delenv(key)
    control = service.host.Control(root)
    monkeypatch.setattr(updater, "installed_layout", lambda _: updater.LAYOUT[updater.update_plan.NEW])
    with pytest.raises(service.host.Refused):
        control._layout()
    (root / ".env").touch()
    control._layout()
    monkeypatch.setattr(service.host, "ROOT", root)
    with pytest.raises(service.host.Refused):
        control._layout()


def test_interrupted_recovery_matches_original_container(desktop):
    lib = desktop.home
    _, docker, found, _ = lib.control._snapshot()
    docker.run.side_effect = OSError
    invoke(desktop, "backup_now")
    assert lib.interrupted.exists() and desktop.message == service.START_ERROR
    docker.run.reset_mock(side_effect=True)
    found["app"] = ("other", "exited", "")
    with pytest.raises(updater.Stop):
        lib.recover()
    docker.run.assert_not_called()
    found["app"] = ("app-cid", "exited", "")
    lib.recover()
    docker.run.assert_called_once_with("start", "app-cid")
    assert not lib.interrupted.exists() and lib.settings()["last"]["message"] == service.INTERRUPTED


def overdue(desktop):
    lib = desktop.home
    invoke(desktop, "backup_schedule", dict(service.BASE, frequency="daily"))
    assert not desktop.error
    updater.save(lib.config, dict(lib.settings(), next=1))


def test_cancel_and_project_lock_exclude_worker(desktop):
    lib = desktop.home
    overdue(desktop)
    with updater.exclusive(lib.folder), pytest.raises(OSError):
        lib.due()
    for path in [lib.control.pending, lib.control.restoring, lib.control.restored]:
        path.touch()
        with pytest.raises(updater.Stop):
            lib.due()
        path.unlink()
    invoke(desktop, "backup_schedule", service.BASE)
    lib.due()
    assert lib.settings()["next"] is None
    lib.control._snapshot()[1].snapshot.assert_not_called()


def test_failed_job_has_backoff(desktop):
    overdue(desktop)
    lib = desktop.home
    docker = lib.control._snapshot()[1]
    docker.snapshot.side_effect = OSError()
    with pytest.raises(updater.Stop):
        lib.due()
    data = lib.settings()
    assert data["retry"] == data["last"]["at"] + 1800 and not data["last"]["ok"]
    assert lib.view(True, "installed")["next"] == data["retry"]
    lib.due()
    assert docker.snapshot.call_count == 1


def test_worker_one_catchup_and_shutdown(desktop, monkeypatch):
    lib = desktop.home
    overdue(desktop)
    spawn = Mock()
    monkeypatch.setattr(service, "spawn", spawn)
    desktop.ensure_worker()
    desktop.ensure_worker()
    spawn.assert_called_once_with(lib.root)
    monkeypatch.setattr(service, "Library", lambda _: lib)
    ticks = []

    def step(delay):
        ticks.append(delay)
        assert lib.active() and len(ticks) <= 2
        if len(ticks) == 2:
            invoke(desktop, "backup_schedule", service.BASE)
    backup_worker.run(lib.root, sleep=step)
    assert ticks == [20, 20] and not lib.active()
    row, = lib.view(True, "installed")["items"]
    assert row["reason"] == "scheduled" and row["valid"]


@pytest.mark.parametrize("case", ["changed", "expired", "installed", "wrong", "cancel", "success"])
def test_preview_is_one_time_and_rechecks_data(desktop, tmp_path, monkeypatch, case):
    lib = desktop.home
    disk = tmp_path / "disk"
    disk.mkdir(mode=0o700)
    key = tmp_path / "private.key"
    secret = store.key(updater.private(lib.folder), create=True)
    store.export_key(secret, key)
    with store.stage(disk) as stage:
        populate(stage)
        item = store.publish(stage, secret, updater._helper_version())
    folder = disk / item["id"]
    desktop.select_copy(lambda kind: folder if kind == "restore_pick" else key, lambda _: None)
    preview = desktop.decorate(dict(state="fresh", actions=["install"]), True)
    assert set(preview["actions"]) == {"restore_confirm", "restore_cancel"}
    fields = dict(token=preview["backups"]["preview"]["token"], port=8123)
    assert item["id"] not in json.dumps(preview) and str(key) not in json.dumps(preview)
    restore = Mock()
    monkeypatch.setattr(backup_restore, "restore", restore)
    if case != "installed":
        lib.control._snapshot.return_value = (dict(state="fresh"),)
    if case == "changed":
        (folder / "archive.tar").write_bytes(b"bad")
    if case == "expired":
        desktop.preview = (*desktop.preview[:-1], desktop.preview[-1] - 601)
    if case == "wrong":
        fields.update(token="f"*32)
    if case == "cancel":
        invoke(desktop, "restore_cancel")
    invoke(desktop, "restore_confirm", fields)
    if case == "success":
        assert not desktop.error and restore.call_count == 1
        assert restore.call_args.args[1] != folder and restore.call_args.args[2] == 8123
    else:
        restore.assert_not_called()
    invoke(desktop, "restore_confirm", fields)
    assert desktop.error and restore.call_count == int(case == "success")
