from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from src.api import panel_login
from src.config import settings
from src.mail import hermes_learning as learning, hermes_memory as memory
from test_folder_threading import panel  # noqa: F401

PATH = "settings/memory"


async def apply(http, previous, action, **kwargs):
    response = await http.put(PATH, json=dict(action=action, revision=previous["revision"], **kwargs))
    assert response.status_code == 200, response.text
    assert response.json() == (await http.get(PATH)).json()
    return response.json()


@pytest.mark.asyncio
async def test_manual_memory_persistence_scope_and_early_setup(panel, monkeypatch):
    http, _ = panel
    initial = await http.get(PATH)
    assert initial.status_code == 200 and "no-store" in initial.headers["Cache-Control"]
    assert not initial.json()["items"] and not learning._file().exists()
    current = await apply(http, initial.json(), "add", text="  Show quantities in boxes ")
    key = current["items"][0]["id"]
    assert current["items"] == [dict(id=key, source="owner", text="Show quantities in boxes")]
    assert memory.confirmed_context() == ["Show quantities in boxes"]
    assert learning._checkpoint(654)[:2] == (655, 654)
    assert learning.read_mode() == learning.LearningMode()
    assert learning.learned_work_context() == []
    for attr in ("imap_user", "app_auth_username"):
        with monkeypatch.context() as change:
            change.setattr(settings, attr, "other@example.test")
            assert not memory.confirmed_context()
            assert not (await http.get(PATH)).json()["items"]
            stale = dict(revision=current["revision"], action="delete", id=key)
            assert (await http.put(PATH, json=stale)).status_code == 409
    updated = await apply(http, current, "edit", id=key, text="Показывать количество в штуках")
    assert memory.confirmed_context() == ["Показывать количество в штуках"]
    assert (await http.put(PATH, json=dict(revision=current["revision"], action="delete", id=key))).status_code == 409
    assert not (await apply(http, updated, "delete", id=key))["items"]
    assert not memory.confirmed_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["edit", "delete"])
async def test_legacy_observations_and_provider_finishing_after_change(panel, operation):
    http, _ = panel
    _, _, mode = learning._checkpoint(4)
    pair = ("MOQ", "order")
    other = ("MOQ", "price")
    # Private pre-H3 store. Old versions have no exclusions or work facts.
    with closing(learning._connect()) as db, db:
        db.execute("DROP TABLE forgotten_associations")
        db.executemany("INSERT INTO evidence VALUES (?,?,?)",
                       [(term, process, topic) for term, process in (pair, other, ("OTP", "order"))
                        for topic in ("hidden-one", "hidden-two")] + [("SKU", "order", "unconfirmed")])
    data = (await http.get(PATH)).json()
    assert len(data["items"]) == 2 and "hidden" not in str(data) and "OTP" not in str(data)
    assert all(row["source"] == "observed" for row in data["items"])
    key = next(x["id"] for x in data["items"] if x["text"] == "MOQ — " + learning.PROCESSES["order"])
    change = {"text": "MOQ относится к каждой модели"} if operation == "edit" else {}
    result = await apply(http, data, operation, id=key, **change)
    assert len(result["items"]) == 1 + bool(change)
    if change:
        corrected = result["items"][0]
        assert corrected["source"] == "corrected" and memory.confirmed_context() == [change["text"]]
        result = await apply(http, result, "delete", id=corrected["id"])
    assert memory.confirmed_context() == []
    next_batch = [(*pair, "hidden-three"), (*pair, "hidden-four"), (*other, "new")]
    learning._save(1, 5, next_batch, True, mode, [5])
    assert learning.learning_status()["arrival_cursor"] == 5
    assert learning.learned_work_context() == [{"term": "MOQ", "process": learning.PROCESSES["price"]}]
    assert (await http.get(PATH)).json() == result
    with closing(learning._connect(readonly=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM evidence WHERE term=? AND process=?", pair).fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM work_facts").fetchone() == (0,)


@pytest.mark.asyncio
async def test_access_and_bad_requests_do_not_echo_memory(panel, monkeypatch):
    http, _ = panel
    rev = (await http.get(PATH)).json()["revision"]
    for change in (dict(text=" "), dict(text="PRIVATE" * 50), dict(text="PRIVATE\nline"),
                   dict(text="PRIVATE password: test"), dict(text="PRIVATE@foo.test"),
                   dict(text="PRIVATE\u202e"), dict(text="PRIVATE", source="owner"),
                   dict(text="PRIVATE", id="a"*32), dict(action="edit", text="PRIVATE"),
                   dict(action="delete", id="b"*32, text="PRIVATE")):
        response = await http.put(PATH, json=dict(action="add", revision=rev) | change)
        assert response.status_code == 422 and "PRIVATE" not in response.text
    assert not learning._file().exists()
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await http.get(PATH)).status_code == 401
    assert (await http.put(PATH, json={})).status_code == 401


@pytest.mark.asyncio
async def test_damaged_storage_fails_closed(panel):
    http, _ = panel
    initial = memory.read()
    learning._checkpoint(2)
    raw = b"broken-private-store"
    learning._file().write_bytes(raw)
    assert (await http.get(PATH)).status_code == 503
    response = await http.put(PATH, json=dict(revision=initial["revision"], action="add", text="new"))
    assert response.status_code == 503 and "private-store" not in response.text
    assert learning._file().read_bytes() == raw and not memory.confirmed_context()


def test_concurrent_updates_and_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(memory, "LIMIT", 1)
    rev = memory.read()["revision"]

    def add(text):
        try:
            return memory.update(memory.Change(revision=rev, action="add", text=text))
        except memory.Conflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(add, ("English replies", "Short replies")))
    assert results.count(None) == 1
    current = memory.read()
    assert len(current["items"]) == 1
    with pytest.raises(memory.InvalidChange):
        memory.update(memory.Change(action="add", text="other", revision=current["revision"]))
    memory.update(memory.Change(action="edit", id=current["items"][0]["id"], text="short", revision=current["revision"]))
    assert memory.confirmed_context() == ["short"]
