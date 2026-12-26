"""Versioned editor libraries, independent from the legacy default signature."""
import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import panel_login
from src.config import settings
from src.db import ComposeLibrary, ComposeSignature, get_engine, init_db
from tests.test_compose_api import panel  # noqa: F401

SIGNATURE = "http://localhost/api/workspace/signature"
URL = SIGNATURE + "/library"
EMPTY = {"version": 0, "templates": [], "signatures": []}
pytestmark = pytest.mark.asyncio


async def test_defaults_are_editable_and_empty_library_stays_empty(panel):
    http = panel.http
    first = await http.get(URL)
    assert first.status_code == 200 and "no-store" in first.headers["cache-control"]
    library = first.json()
    assert library["version"] == 0 and library["signatures"] == []
    a, b = library["templates"]
    assert "{{Номер поставки}}" in a["text"] and "{{Дата приёмки}}" in a["text"]
    assert "{{Документ}}" in b["text"] and "{{Номер заказа}}" in b["text"]
    library["templates"].append({"name": "  Окно ", "text": "Первая\r\n{{Дата}}\n{{Дата}}"})
    library["signatures"] = [{"name": "Полная", "text": "Name\r\nTeam"}, {"name": "Краткая", "text": "Name"}]
    saved = (await http.put(URL, json=library)).json()
    assert saved["templates"][-1] == {"name": "Окно", "text": "Первая\n{{Дата}}\n{{Дата}}"}
    assert saved["signatures"][0]["text"] == "Name\nTeam"
    assert saved["version"] == 1 and (await http.get(URL)).json() == saved
    assert (await http.put(URL, json={**EMPTY, "version": 1})).status_code == 200
    assert (await http.get(URL)).json() == {**EMPTY, "version": 2}


async def test_concurrent_initial_and_later_edits_do_not_overwrite(panel):
    for version in (0, 1):
        writes = [panel.http.put(URL, json={**EMPTY, "version": version,
                  "signatures": [{"name": "Sign", "text": title}]}) for title in ("First", "Second")]
        results = await asyncio.gather(*writes)
        assert sorted(r.status_code for r in results) == [200, 409]
        winner, = [r.json() for r in results if r.status_code == 200]
        assert winner["version"] == version + 1 and (await panel.http.get(URL)).json() == winner


async def test_scope_and_login(panel, monkeypatch):
    http = panel.http
    saved = (await http.put(URL, json={**EMPTY, "templates": [{"name": "X", "text": "private"}]})).json()
    with monkeypatch.context() as account:
        account.setattr(settings, "imap_user", "other@example.test")
        assert "private" not in (await http.get(URL)).text
        assert (await http.put(URL, json=saved)).status_code == 409
        assert (await http.put(URL, json=EMPTY)).status_code == 200
    assert (await http.get(URL)).json() == saved
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda user, password: True)
    for method in ("GET", "PUT"):
        response = await http.request(method, URL, json=EMPTY if method == "PUT" else None, auth=("other", "session"))
        assert response.status_code == 403 and "private" not in response.text


@pytest.mark.parametrize("changes", [
    {"owner": "other"}, {"version": True}, {"signatures": [{"name": " ", "text": "private"}]},
    {"templates": [{"name": "a", "text": "private"}, {"name": " A ", "text": "other"}]},
    {"signatures": [{"name": "One", "text": "private"}, {"name": "one", "text": "other"}]},
    {"templates": [{"name": "a\nb", "text": "private"}]},
    {"templates": [{"name": "a", "text": "private\n{{ }}"}]},
    {"templates": [{"name": "a", "text": "{{private"}]},
    {"signatures": [{"name": "a", "text": "private\x00"}]},
    {"templates": [{"name": "a", "text": "private" * 3000}]},
    {"signatures": [{"name": "a", "text": "private" * 600}]},
])
async def test_reject_invalid_library_without_disclosing_text(panel, changes):
    response = await panel.http.put(URL, json={**EMPTY, **changes})
    assert response.status_code == 422 and "private" not in response.text
    assert (await panel.http.get(URL)).json()["version"] == 0


async def test_library_never_replaces_default_or_existing_draft(panel):
    http = panel.http
    default = {"text": "Original", "enabled": True, "version": 0}
    assert (await http.put(SIGNATURE, json=default)).status_code == 200
    library = {**EMPTY, "signatures": [{"name": "Short", "text": "New"}]}
    assert (await http.put(URL, json=library)).status_code == 200
    existing = (await http.post("new", json={"request_id": str(uuid4())})).json()
    assert existing["body"].endswith("Original")
    new_default = {"text": library["signatures"][0]["text"], "enabled": True, "version": 1}
    assert (await http.put(SIGNATURE, json=new_default)).status_code == 200
    assert (await http.put(URL, json={**EMPTY, "version": 1})).status_code == 200
    later = (await http.post("new", json={"request_id": str(uuid4())})).json()
    assert later["body"].endswith("New")
    assert (await http.get(existing["id"])).json() == existing


@pytest.mark.parametrize("local", [False, True])
async def test_library_migration_preserves_existing_default(local):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/e813ac50fd67_compose_library.py"
    spec = spec_from_file_location("editor_library", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)

    def run(conn, direction):
        migration.op = Operations(MigrationContext.configure(conn))
        getattr(migration, direction)()

    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine)
    try:
        await init_db(engine)
        async with sessions() as db:
            db.add(ComposeSignature(owner="a", version=5, text="Existing signature", enabled=True))
            await db.commit()
        async with engine.begin() as conn:
            await conn.run_sync(run, "downgrade")
            if not local:
                await conn.run_sync(run, "upgrade")
        if local:
            await init_db(engine)
        async with sessions() as db:
            assert await db.get(ComposeLibrary, "a") is None
            db.add(ComposeLibrary(owner="a", version=1, templates=[], signatures=[{"name": "a", "text": "b"}]))
            await db.commit()
        await init_db(engine)
        async with sessions() as db:
            assert (await db.get(ComposeLibrary, "a")).signatures[0]["text"] == "b"
            active = await db.get(ComposeSignature, "a")
            assert active.enabled and active.text == "Existing signature" and active.version == 5
    finally:
        await engine.dispose()
