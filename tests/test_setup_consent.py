"""D19 learning consent tests use synthetic mail and never contact a provider."""
from contextlib import closing
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import SecretStr
import pytest

from src.config import settings
from src.db import Email
from src.mail import hermes_learning as learning
from src.mail.message_marks import owner_key
from src.main import app
from test_folder_threading import panel  # noqa: F401
from test_hermes_learning import add_mail, store  # noqa: F401


@pytest.fixture
def wizard(monkeypatch):
    monkeypatch.setattr(settings, "app_setup_key", SecretStr("a" * 64))
    monkeypatch.setattr(settings, "imap_enabled", False)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(settings, "hermes_background_learning_enabled", True)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "hermes_api_url", "https://hermes.example.test")


async def received(sessions, key, when):
    await add_mail(sessions, key, f"Offer {key}")
    async with sessions.begin() as db:
        (await db.get(Email, key)).received_at = when


@pytest.mark.asyncio
async def test_fresh_restart_missing_or_invalid_consent_never_dispatches(store, wizard):
    await add_mail(store, 1, "Sample")
    provider = AsyncMock()
    assert learning.read_mode().scope == "off"
    assert await learning.learn_batch(store, provider) == (0, False)
    assert not learning._file().exists()
    learning._checkpoint(1)
    assert await learning.learn_batch(store, provider) == (0, False)
    learning.setup_mode("off")
    assert await learning.learn_batch(store, provider) == (0, False)
    previous = learning.setup_mode("archive")
    with closing(learning._connect()) as db, db:
        db.execute("UPDATE learning_consent SET boundary=NULL")
    with pytest.raises(ValueError):
        await learning.learn_batch(store, provider)
    with closing(learning._connect()) as db, db:
        db.execute("DROP TABLE learning_consent")
    assert await learning.learn_batch(store, provider) == (0, False)
    assert learning.read_mode().scope == "off"
    assert previous.scope == "archive"
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_only_covers_late_imports_but_no_new_arrivals(store, wizard):
    calls = []

    async def provider(messages):
        calls.append([row["id"] for row in json.loads(messages[-1]["content"])])
        return '{"observations":[]}', False

    archive = learning.setup_mode("archive")
    assert learning.read_mode() == archive
    before = archive.since - timedelta(seconds=1)
    after = archive.since + timedelta(days=1)
    await received(store, 1, before)
    await received(store, 2, archive.since)
    await received(store, 3, after)
    assert await learning.learn_batch(store, provider) == (1, True)
    await received(store, 4, before)
    assert await learning.learn_batch(store, provider) == (1, True)
    assert await learning.learn_batch(store, provider) == (0, False)
    assert calls == [[1], [4]]
    assert learning.setup_mode("archive").since == archive.since
    learning.setup_mode("off")
    await received(store, 5, before)
    assert await learning.learn_batch(store, provider) == (0, False)
    new = learning.set_consent("2", "new", 5)
    await received(store, 6, before)
    await received(store, 7, new.since)
    assert await learning.learn_batch(store, provider) == (1, True)
    assert calls[-1] == [7]
    learning.setup_mode("all")
    for _ in range(5):
        if not (await learning.learn_batch(store, provider)).scanned:
            break
    assert sorted(i for group in calls for i in group) == list(range(1, 8))
    learning.setup_mode("archive")
    assert await learning.learn_batch(store, provider) == (0, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["archive", "new", "off", "all"])
async def test_connecting_mail_later_keeps_original_boundary(store, wizard, monkeypatch, scope):
    owner = owner_key()
    previous = learning.setup_mode(scope)
    monkeypatch.setattr(settings, "imap_user", "later@example.test")
    monkeypatch.setattr(settings, "imap_enabled", True)
    assert owner_key() == owner
    assert learning.read_mode() == previous
    monkeypatch.setattr(settings, "app_setup_key", SecretStr("b" * 64))
    assert owner_key() != owner
    assert learning.read_mode().scope == "off"
    assert learning.read_mode().revision == 0


@pytest.mark.asyncio
async def test_revocation_prevents_in_flight_dispatch(store, wizard, monkeypatch):
    await add_mail(store, 1, "Sample")
    learning.setup_mode("all")
    original = learning._excerpt

    def revoke(*args):
        learning.setup_mode("off")
        return original(*args)

    monkeypatch.setattr(learning, "_excerpt", revoke)
    provider = AsyncMock()
    assert await learning.learn_batch(store, provider) == (0, False)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_settings_offer_four_modes_only_for_browser_installations(panel, monkeypatch):
    http, _ = panel
    path = "settings/learning"
    legacy = (await http.get(path)).json()
    assert set(legacy) == {"revision", "mode", "since", "enabled"}
    for mode in ("off", "archive"):
        assert (await http.put(path, json={"mode": mode, "revision": "0"})).status_code == 422
    learning._checkpoint(0)
    monkeypatch.setattr(settings, "app_setup_key", SecretStr("a" * 64))
    monkeypatch.setattr(app.state, "wizard", SimpleNamespace(owner=True), raising=False)
    monkeypatch.setattr(settings, "hermes_background_learning_enabled", True)
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("synthetic"))
    monkeypatch.setattr(settings, "hermes_api_url", "https://hermes.example.test")
    result = (await http.get(path)).json()
    assert result["mode"] == "off" and not result["enabled"] and result["available"]
    assert result["modes"] == ["off", "new", "archive", "all"]
    for mode in ("archive", "new", "all", "off"):
        payload = {"mode": mode, "revision": result["revision"]}
        response = await http.put(path, json=payload)
        assert response.status_code == 200
        result = response.json()
        assert result["mode"] == mode and result["enabled"] == (mode != "off")
        assert bool(result["since"]) == (mode in ("new", "archive"))
        assert (await http.get(path)).json() == result
        assert (await http.put(path, json=payload)).status_code == 409
