"""Owner's Community update API. A fake catalog and volume stand in for GitHub and Docker."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.api import community_updates as updates
from src.api import panel_login, update_catalog
from src.config import settings
from test_folder_threading import panel  # noqa: F401


CURRENT = "0.9.0"
NEW = "0.9.1"
PREVIOUS = "0.8.0"
LEASE = "a" * 32
RELEASE = dict(version=NEW, notes="Fixes", published_at="2026-03-01T10:00:00Z")
PREFS = dict(channel="stable", background=False, notify=True)
INSTALL = dict(version=NEW, confirm=True)
ROLLBACK = dict(version=PREVIOUS, confirm=True)
WRITES = {
    "preferences": PREFS,
    "check": None,
    "defer": dict(version=NEW),
    "install": INSTALL,
    "rollback": ROLLBACK,
}


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    discover = Mock(return_value=RELEASE)
    monkeypatch.setattr(updates, "__version__", CURRENT)
    monkeypatch.setattr(update_catalog, "discover", discover)
    monkeypatch.setattr(update_catalog, "_fetch", Mock(side_effect=AssertionError("Unexpected network access")))
    return discover


def stamp(seconds=0):
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def worker(**changes):
    state = dict(current=CURRENT, lease=LEASE, heartbeat=stamp(), rollback=PREVIOUS)
    state.update(changes)
    updates._write("status", state)


async def check(http):
    reply = await http.post("updates/check")
    assert reply.status_code == 200
    return reply.json()


async def test_cookie_required_for_every_endpoint(panel, monkeypatch, catalog):
    http, _ = panel
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda user, password: True)
    for enabled, auth, code in ((True, None, 401), (True, ("cli", "test"), 403), (False, None, 403)):
        monkeypatch.setattr(settings, "app_auth_enabled", enabled)
        assert (await http.get("updates", auth=auth)).status_code == code
        for route, data in WRITES.items():
            reply = await http.post("updates/" + route, json=data, auth=auth)
            assert reply.status_code == code, route
    catalog.assert_not_called()
    assert not updates._read("request") and not updates._read("preferences")


async def test_cross_origin_and_missing_origin_cannot_write(panel, catalog):
    http, _ = panel
    del http.headers["Sec-Fetch-Site"]
    for headers in ({}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://other.example.test"}):
        for route, data in WRITES.items():
            reply = await http.post("updates/" + route, json=data, headers=headers)
            assert reply.status_code == 403, route
    catalog.assert_not_called()
    assert not updates._read("request") and not updates._read("preferences")


async def test_defaults_channel_notifications_and_version_specific_deferral(panel, catalog):
    http, _ = panel
    initial = await http.get("updates")
    assert initial.status_code == 200 and "no-store" in initial.headers["Cache-Control"]
    assert initial.json().items() >= dict(PREFS, current=CURRENT, worker=False, checked_at=None,
                                          available=None, job=None, rollback=None).items()
    catalog.assert_not_called()
    assert (await check(http))["available"] == RELEASE
    catalog.assert_called_once_with(CURRENT, "stable")
    assert (await http.post("updates/defer", json=dict(version=PREVIOUS))).status_code == 409
    before = datetime.now(UTC) + timedelta(days=1)
    until = (await http.post("updates/defer", json=dict(version=NEW))).json()["deferred_until"]
    assert before <= datetime.fromisoformat(until) <= datetime.now(UTC) + timedelta(days=1)
    assert (await check(http))["deferred_until"] == until
    catalog.return_value = dict(RELEASE, version="0.9.2")
    assert (await check(http))["deferred_until"] is None

    preferences = dict(channel="rc", background=True, notify=False)
    saved = await http.post("updates/preferences", json=preferences)
    assert saved.status_code == 200
    assert saved.json().items() >= dict(preferences, available=None, checked_at=None).items()
    assert (await http.get("updates")).json() == saved.json()
    assert catalog.call_count == 3
    catalog.return_value = dict(RELEASE, version="0.10.0-rc.1")
    assert (await check(http))["available"] == catalog.return_value
    catalog.assert_called_with(CURRENT, "rc")
    catalog.return_value = None
    state = await check(http)
    assert state["available"] is None and state["error"] is None and not state["notify"]


async def test_invalid_preferences_and_private_state_errors(panel, monkeypatch, catalog):
    http, _ = panel
    for payload in (dict(PREFS, channel="PRIVATE"), dict(PREFS, notify="yes"), dict(PREFS, url="PRIVATE")):
        reply = await http.post("updates/preferences", json=payload)
        assert reply.status_code == 422 and "PRIVATE" not in reply.text
    assert not updates._read("preferences")
    for raw in (b"PRIVATE", b"[]", b'{"value":"' + b"x" * 65536 + b'"}'):
        updates.write_private(updates._path("preferences"), raw)
        reply = await http.get("updates")
        assert reply.status_code == 503 and "PRIVATE" not in reply.text
        assert (await http.post("updates/check")).status_code == 503
    catalog.assert_not_called()
    updates._write("preferences", {})
    monkeypatch.setattr(updates, "write_private", Mock(side_effect=OSError("PRIVATE")))
    reply = await http.post("updates/preferences", json=PREFS)
    assert reply.status_code == 503 and "PRIVATE" not in reply.text


async def test_invalid_saved_values_fail_closed_before_discovery(panel, catalog):
    http, _ = panel
    for invalid in (
        dict(background="false"), dict(background=1), dict(notify="true"), dict(channel="PRIVATE"),
        dict(installed="PRIVATE"), dict(available="PRIVATE"), dict(available=dict(RELEASE, version="PRIVATE")),
        dict(available=dict(RELEASE, notes=[])), dict(available=dict(RELEASE, published_at="PRIVATE")),
        dict(checked_at="PRIVATE"), dict(deferred_until="2026-03-01"), dict(error=False),
        dict(unexpected="PRIVATE"),
    ):
        record = dict(installed=CURRENT, background=True) | invalid
        updates._write("preferences", record)
        for reply in (await http.get("updates"), await http.post("updates/check")):
            assert reply.status_code == 503 and "PRIVATE" not in reply.text
        with pytest.raises(updates.HTTPException) as exc:
            await updates._check(automatic=True)
        assert exc.value.status_code == 503
        assert updates._read("preferences") == record
    catalog.assert_not_called()


async def test_discovery_errors_and_switching_installed_version_clear_stale_state(panel, catalog, monkeypatch):
    http, _ = panel
    await check(http)
    await http.post("updates/defer", json=dict(version=NEW))
    catalog.side_effect = update_catalog.CatalogError("Catalog unavailable")
    failed = await check(http)
    assert failed["error"] == "Catalog unavailable" and failed["checked_at"]
    assert failed["available"] is None and failed["deferred_until"] is None
    catalog.side_effect = None
    assert (await check(http))["error"] is None
    await http.post("updates/defer", json=dict(version=NEW))
    monkeypatch.setattr(updates, "__version__", NEW)
    after = (await http.get("updates")).json()
    assert after["current"] == NEW
    assert after["checked_at"] is after["available"] is after["deferred_until"] is None


async def test_only_explicit_owner_confirmation_for_known_versions(panel):
    http, _ = panel
    worker()
    await check(http)
    for action, target in (("install", INSTALL), ("rollback", ROLLBACK)):
        for payload in (dict(version=target["version"]), dict(target, confirm=False), dict(target, confirm=1),
                        dict(target, confirm="true"), dict(target, source="PRIVATE"), dict(target, lease=LEASE)):
            reply = await http.post("updates/" + action, json=payload)
            assert reply.status_code == 422 and "PRIVATE" not in reply.text
        wrong = await http.post("updates/" + action, json=dict(target, version="0.9.2"))
        assert wrong.status_code == 409
    assert not updates._read("request")


async def test_install_requires_fresh_newer_release_and_matching_heartbeat(panel):
    http, _ = panel
    await check(http)
    assert (await http.post("updates/install", json=INSTALL)).status_code == 409
    for changes in (dict(lease="bad"), dict(heartbeat=stamp(51)), dict(heartbeat=stamp(-60)),
                    dict(current=PREVIOUS), dict(heartbeat=None)):
        worker(**changes)
        assert not (await http.get("updates")).json()["worker"]
        assert (await http.post("updates/install", json=INSTALL)).status_code == 409
        assert (await http.post("updates/rollback", json=ROLLBACK)).status_code == 409
    worker()
    for version, age in ((CURRENT, 0), (PREVIOUS, 0), (NEW, 86401), (NEW, -60)):
        updates._write("preferences", dict(installed=CURRENT, available=dict(RELEASE, version=version),
                                           checked_at=stamp(age)))
        reply = await http.post("updates/install", json=dict(INSTALL, version=version))
        assert reply.status_code == 409
    assert not updates._read("request")


async def test_queued_and_accepted_jobs_block_duplicates_then_allow_confirmed_rollback(panel):
    http, _ = panel
    worker()
    await check(http)
    reply = await http.post("updates/install", json=INSTALL)
    assert reply.status_code == 200 and reply.json()["job"]["phase"] == "queued"
    assert "lease" not in reply.json()
    first = updates._read("request")
    assert first.items() >= dict(action="install", current=CURRENT, version=NEW, channel="stable", lease=LEASE).items()
    assert len(first["id"]) == 32
    for phase in ("queued", "building"):
        if phase == "building":
            worker(accepted=first["id"], job=dict(phase=phase, version=NEW, action="install"))
        assert (await http.get("updates")).json()["job"]["phase"] == phase
        assert (await http.post("updates/install", json=INSTALL)).status_code == 409
        assert (await http.post("updates/rollback", json=ROLLBACK)).status_code == 409
        assert updates._read("request") == first
    done = dict(phase="completed", action="install", version=NEW)
    worker(accepted=first["id"], job=done, history=[done])
    reply = await http.post("updates/rollback", json=ROLLBACK)
    assert reply.status_code == 200 and reply.json()["history"] == [done]
    request = updates._read("request")
    assert request["id"] != first["id"] and request["lease"] == LEASE
    assert request["action"] == "rollback" and request["version"] == PREVIOUS
    assert (await http.post("updates/rollback", json=ROLLBACK)).status_code == 409


async def test_expired_request_and_previous_worker_lease_do_not_block_retry(panel):
    http, _ = panel
    worker()
    await check(http)
    await http.post("updates/install", json=INSTALL)
    pending = updates._read("request")
    updates._write("request", dict(pending, updated_at=stamp(121)))
    assert (await http.get("updates")).json()["job"]["phase"] == "failed"
    assert (await http.post("updates/install", json=INSTALL)).status_code == 200
    assert updates._read("request")["id"] != pending["id"]
    worker(lease="b" * 32)
    abandoned = (await http.get("updates")).json()["job"]
    assert abandoned["phase"] == "failed" and "перезапустился" in abandoned["message"]
    assert (await http.post("updates/install", json=INSTALL)).status_code == 200
    assert updates._read("request")["lease"] == "b" * 32


async def test_background_is_opt_in_rate_limited_and_excludes_parallel_checks(panel, catalog):
    http, _ = panel
    await updates._check(automatic=True)
    catalog.assert_not_called()
    await http.post("updates/preferences", json=dict(PREFS, background=True))
    async with updates._check_lock:
        await updates._check(automatic=True)
        assert (await http.post("updates/check")).status_code == 409
    catalog.assert_not_called()
    await updates._check(automatic=True)
    await updates._check(automatic=True)
    catalog.assert_called_once_with(CURRENT, "stable")
    updates._write("preferences", dict(updates._prefs(), checked_at=stamp(86401)))
    await updates._check(automatic=True)
    assert catalog.call_count == 2
    await http.post("updates/preferences", json=PREFS)
    updates._write("preferences", dict(updates._prefs(), checked_at=None))
    await updates._check(automatic=True)
    assert catalog.call_count == 2


async def test_inflight_discovery_does_not_override_changed_preferences(panel, monkeypatch):
    http, _ = panel
    for change in (dict(channel="rc"), dict(background=False)):
        await http.post("updates/preferences", json=dict(PREFS, background=True))

        async def change_during_check(func, *args):
            await http.post("updates/preferences", json=dict(PREFS, background=True) | change)
            return func(*args)

        monkeypatch.setattr(updates, "asyncio", SimpleNamespace(to_thread=change_during_check))
        await updates._check(automatic=True)
        result = (await http.get("updates")).json()
        assert result.items() >= change.items() and result["available"] is None and result["checked_at"] is None


async def test_background_loop_survives_unreadable_preferences_and_can_stop(panel, monkeypatch, catalog):
    updates.write_private(updates._path("preferences"), b"broken")
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(updates, "asyncio", SimpleNamespace(sleep=pause))
    with pytest.raises(asyncio.CancelledError):
        await updates.background_checks()
    pause.assert_awaited_once()
    catalog.assert_not_called()


@pytest.mark.parametrize("action,current,target,direction", [
    ("install", "0.10.0", "0.11.0", "upgrade"),
    ("rollback", "0.11.0-rc.1", "0.10.0", "downgrade"),
    ("rollback", "0.14.0", "0.13.0", "downgrade"),
])
async def test_schema_consent_is_bound_to_runtime_and_target(panel, monkeypatch, catalog,
                                                           action, current, target, direction):
    http, _ = panel
    monkeypatch.setattr(updates, "__version__", current)
    if action == "install":
        catalog.return_value = dict(RELEASE, version=target)
        await check(http)
    endpoint = "updates/" + action
    plain = dict(version=target, confirm=True)
    consent = dict(plain, migration=True)
    values = dict(current=current, rollback=target if action == "rollback" else None)
    worker(**values)
    view = (await http.get("updates")).json()
    before, after = ("a6c881f20ed3", "f4e3b2ca1100") if direction == "upgrade" else ("f4e3b2ca1100", "a6c881f20ed3")
    if current == "0.14.0":
        before, after = "f6b81d430014", "f4e3b2ca1100"
    assert view[action + "_migration"] == dict(from_revision=before, to_revision=after, direction=direction)
    assert view["migration_supported"] is False
    assert (await http.post(endpoint, json=consent)).status_code == 409
    worker(**values, migration_supported="true")
    assert (await http.post(endpoint, json=consent)).status_code == 409
    worker(**values, migration_supported=True)
    if current == "0.14.0":
        assert (await http.get("updates")).json()["migration_supported"] is False
        assert (await http.post(endpoint, json=consent)).status_code == 409
        worker(**values, migration_supported=True, sync_migration_supported=True)
    assert (await http.get("updates")).json()["migration_supported"] is True
    for bad in (plain, dict(plain, migration=False), dict(consent, version="0.11.1")):
        assert (await http.post(endpoint, json=bad)).status_code == 409
    for bad in (dict(plain, migration=1), dict(plain, migration="true"), dict(consent, sql="untrusted")):
        assert (await http.post(endpoint, json=bad)).status_code == 422
    assert not updates._read("request")
    assert (await http.post(endpoint, json=consent)).json()["job"]["phase"] == "queued"
    queued = updates._read("request")
    assert queued["migration"] is True and queued["current"] == current and queued["version"] == target
    assert "sql" not in queued and "from_revision" not in queued and "to_revision" not in queued
    assert (await http.post(endpoint, json=consent)).status_code == 409
    assert updates._read("request") == queued


async def test_regular_update_must_not_request_a_migration(panel):
    http, _ = panel
    worker(migration_supported=True)
    assert (await check(http))["install_migration"] is None
    assert (await http.post("updates/install", json=dict(INSTALL, migration=True))).status_code == 409
    assert not updates._read("request")
    assert (await http.post("updates/install", json=INSTALL)).status_code == 200
    assert "migration" not in updates._read("request")
