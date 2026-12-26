import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from src.api import archive_assist, panel_login
from src.config import settings
from src.db import Email
from src.mail import archive, hermes_learning as learning, sync_preferences
from src.mail.owner_work_profile import _profile_path, read_owner_work_profile
from src.mail.sync_preferences import read_sync
from src.main import app
from test_folder_threading import panel  # noqa: F401
from test_hermes_learning import add_mail


@pytest.mark.asyncio
async def test_profile_edit_is_private_versioned_and_validated(panel, monkeypatch):
    http, _ = panel
    path = "settings/profile"
    initial = await http.get(path)
    assert initial.status_code == 200 and "no-store" in initial.headers["Cache-Control"]
    payload = dict(initial.json(), name="  Test  ", duties=["Check offers"], preferences=["Short replies"])
    saved = await http.put(path, json=payload)
    assert saved.status_code == 200
    assert saved.json() == (await http.get(path)).json()
    assert read_owner_work_profile()["name"] == "Test"
    assert (await http.put(path, json=payload)).status_code == 409
    invalid = await http.put(path, json=dict(saved.json(), role="PRIVATE\nline"))
    assert invalid.status_code == 422 and "PRIVATE" not in invalid.text
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "other@example.test")
        assert (await http.get(path)).json()["name"] is None
        assert (await http.put(path, json=saved.json())).status_code == 409
    _profile_path().write_bytes(b"malformed")
    assert (await http.get(path)).status_code == 503
    assert (await http.put(path, json=payload)).status_code == 503
    assert _profile_path().read_bytes() == b"malformed"


@pytest.mark.asyncio
async def test_sync_wakes_worker_and_enforces_reserve(panel, tmp_path, monkeypatch):
    http, _ = panel
    path = "settings/sync"
    wake = asyncio.Event()
    changed = asyncio.Event()
    monkeypatch.setattr(app.state, "archive_wakeup", wake, raising=False)
    monkeypatch.setattr(app.state, "sync_settings_changed", changed, raising=False)
    initial = (await http.get(path)).json()
    assert initial["interval_seconds"] == 30 and initial["reserve_gb"] == 2
    data = dict(revision=initial["revision"], interval_seconds=60, reserve_gb=5)
    assert (await http.put(path, json=dict(data, interval_seconds=0))).status_code == 422
    assert not wake.is_set()
    saved = await http.put(path, json=data)
    assert saved.status_code == 200 and wake.is_set() and changed.is_set()
    assert read_sync(tmp_path).interval_seconds == 60
    assert (await http.get(path)).json() == saved.json()
    assert (await http.put(path, json=data)).status_code == 409
    with monkeypatch.context() as context:
        context.setattr(archive.shutil, "disk_usage", lambda _: SimpleNamespace(free=4 * 1024**3))
        with pytest.raises(OSError, match="Insufficient"):
            archive.save_original(tmp_path, b"mail")


@pytest.mark.asyncio
async def test_incremental_toggle_preserves_legacy_preferences_and_is_scoped(panel, tmp_path, monkeypatch):
    http, _ = panel
    path = "settings/sync"
    prefs = sync_preferences._path(tmp_path)
    legacy = b'{"interval_seconds":120,"reserve_gb":10}'
    sync_preferences.write_private(prefs, legacy)
    initial = (await http.get(path)).json()
    assert initial["incremental_imap"] is True
    payload = dict(revision=initial["revision"], incremental_imap=False)
    assert (await http.put(path, json=dict(payload, incremental_imap="false"))).status_code == 422
    saved = (await http.put(path, json=payload)).json()
    assert saved["incremental_imap"] is False
    assert (saved["interval_seconds"], saved["reserve_gb"]) == (120, 10)
    assert prefs.read_bytes() == legacy
    assert not read_sync(tmp_path).incremental_imap
    assert (await http.put(path, json=payload)).status_code == 409
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "other@example.test")
        assert read_sync(tmp_path).incremental_imap

    # A client predating the toggle can still save the other two options.
    changed = (await http.put(path, json=dict(revision=saved["revision"], interval_seconds=60))).json()
    assert changed["incremental_imap"] is False
    assert json.loads(prefs.read_bytes()) == {"interval_seconds": 60, "reserve_gb": 10}
    restored = await http.put(path, json=dict(revision=changed["revision"], incremental_imap=True))
    assert restored.json()["incremental_imap"] is True and read_sync(tmp_path).incremental_imap


def test_failed_settings_write_restores_sync_mode(tmp_path, monkeypatch):
    before = read_sync(tmp_path)
    write = sync_preferences.write_private

    def fail_preferences(path, raw):
        if path == sync_preferences._path(tmp_path):
            raise OSError("Sync preferences not writable")
        write(path, raw)

    monkeypatch.setattr(sync_preferences, "write_private", fail_preferences)
    with pytest.raises(OSError):
        sync_preferences.save_sync(tmp_path, sync_preferences.SyncPreferences(
            incremental_imap=False, interval_seconds=60))
    assert read_sync(tmp_path) == before


@pytest.mark.asyncio
async def test_settings_require_login(panel, monkeypatch):
    http, _ = panel
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    for section in ("profile", "sync", "learning"):
        assert (await http.get("settings/" + section)).status_code == 401
        assert (await http.put("settings/" + section, json={})).status_code == 401


@pytest.mark.asyncio
async def test_learning_scope_survives_restart_and_manual_translation_is_independent(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(settings, "imap_enabled", False)
    monkeypatch.setattr(settings, "hermes_background_learning_enabled", False)
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fake"))
    monkeypatch.setattr(learning, "INTERVAL", 0)
    calls = []

    async def provider(messages):
        calls.append([item["id"] for item in json.loads(messages[-1]["content"])])
        return '{"observations":[]}', False

    path = "settings/learning"
    initial = (await http.get(path)).json()
    assert initial == dict(revision="0", mode="all", since=None, enabled=False)
    assert not learning._file().exists()
    await add_mail(sessions, 1, "First offer")
    learning._checkpoint(1)
    await add_mail(sessions, 2, "Unprocessed offer")
    change = {"mode":"new", "revision":"0"}
    result = (await http.put(path, json=change)).json()
    assert result["mode"] == "new" and not result["enabled"] and result["since"]
    assert not learning.enabled()
    assert (await http.get(path)).json() == result
    assert (await http.put(path, json=change)).status_code == 409
    assert (await http.put(path, json=dict(change, revision="1"))).json() == result
    since = learning.read_mode().since
    await add_mail(sessions, 3, "Late import")
    await add_mail(sessions, 4, "New offer")
    async with sessions.begin() as db:
        (await db.get(Email, 3)).received_at = since - timedelta(days=1)
        (await db.get(Email, 4)).received_at = since + timedelta(seconds=1)
    monkeypatch.setattr(settings, "hermes_background_learning_enabled", True)
    assert learning.enabled()
    assert await learning.learn_batch(sessions, provider) == (1, True)
    assert await learning.learn_batch(sessions, provider) == (0, False)
    assert calls == [[4]]
    manual = AsyncMock(return_value=("Перевод", False))
    monkeypatch.setattr(archive_assist, "complete", manual)
    response = await http.post("archive/1/assist", json={"action":"translate"})
    assert response.status_code == 200 and response.json()["text"] == "Перевод"
    manual.assert_awaited_once()
    assert learning.read_mode().since == since
    restored = await http.put(path, json={"mode":"all","revision":"1"})
    assert restored.json()["mode"] == "all" and restored.json()["since"] is None
    await learning.learn_batch(sessions, provider)
    assert calls == [[4], [1, 2, 3]]
    assert await learning.learn_batch(sessions, provider) == (0, False)


@pytest.mark.asyncio
async def test_change_during_batch_preparation_discards_stale_dispatch(panel, monkeypatch):
    _, sessions = panel
    monkeypatch.setattr(settings, "imap_enabled", False)
    await add_mail(sessions, 1, "Supplier MOQ")
    original = learning._excerpt

    def switch(*args):
        learning.change_mode("0", True, 1)
        return original(*args)

    monkeypatch.setattr(learning, "_excerpt", switch)
    provider = AsyncMock()
    assert await learning.learn_batch(sessions, provider) == (0, False)
    provider.assert_not_awaited()
    assert learning.learning_status()["successful_requests"] == 0


@pytest.mark.asyncio
async def test_saved_searches_keep_only_owner_criteria(panel, monkeypatch, tmp_path):
    http, _ = panel
    path = "settings/saved-searches"
    response = await http.get(path)
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    initial = response.json()
    assert initial["items"] == []
    params = dict(q="PRIVATE", scope="folder", filter="unread", source="imap", path="INBOX")
    item = dict(id="d930ba96-a782-419a-bfe1-09a3e4561253", name="Orders", params=params)
    update = dict(initial, items=[item])
    result = await http.put(path, json=update)
    assert result.status_code == 200 and result.json()["items"] == [item]
    assert (await http.get(path)).json() == result.json()
    assert (await http.put(path, json=initial)).status_code == 409
    for extra in [dict(cursor="not-storable"), dict(limit=5), dict(scope="archive"), dict(q="  "),
                  dict(q="PRIVATE\n"), dict(results=["mail"]), dict(path=None)]:
        invalid = dict(result.json(), items=[dict(item, params=params | extra)])
        error = await http.put(path, json=invalid)
        assert error.status_code == 422 and "PRIVATE" not in error.text
    for items in [[item, item], [dict(item, name=" ")]]:
        assert (await http.put(path, json=dict(result.json(), items=items))).status_code == 422
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "other@example.test")
        assert (await http.get(path)).json()["items"] == []
        assert (await http.put(path, json=update)).status_code == 409
    updated = dict(item, params=dict(scope="personal", q="note", filter="all"))
    edited = await http.put(path, json=dict(result.json(), items=[updated]))
    assert edited.json()["items"] == [updated]
    criteria = dict(sender="Anna", period="week", clip=True, timezone="Europe/Moscow")
    dynamic = dict(item, params=dict(scope="archive", q="", filter="all", conditions=criteria))
    filtered = await http.put(path, json=dict(edited.json(), items=[dynamic]))
    assert filtered.json()["items"] == [dynamic]
    assert (await http.get(path)).json() == filtered.json()
    assert (await http.put(path, json=dict(filtered.json(), items=[]))).json() == initial
    damaged = next(tmp_path.glob(".saved-searches-*.json"))
    damaged.write_bytes(b"malformed")
    assert (await http.put(path, json=update)).status_code == 503
    assert damaged.read_bytes() == b"malformed"
