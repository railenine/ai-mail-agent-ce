"""An expansion is a snapshot, not an instruction to mark an entire thread."""
import pytest
from sqlalchemy import select

from src.db import ArchivedFolderMembership, Email
from test_folder_threading import RULES, panel, seed  # noqa: F401


@pytest.mark.asyncio
async def test_selection_respects_folder_rules_and_never_opens_letters(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db)
        letter = await db.get(Email, 7)
        letter.body_text = "x" * 300 + "private tail"
        letter.is_important = True
        await db.commit()
    target = {"path": "Закупки"}
    body = {"mode": "rules", "rules": RULES, "revision": 0}
    assert (await http.put("folder-threading", params=target, json=body)).status_code == 200
    before = (await http.get("selection", params=dict(target, email_id=7)))
    assert before.status_code == 200
    messages = {m["archive_id"]: m for m in before.json()["messages"]}
    assert sorted(messages) == list(range(1, 16))
    assert {i for i, m in messages.items() if m["folder"] == target["path"]} == set(range(1, 16, 2))
    assert messages[7]["is_important"] and not messages[7]["is_favorite"]
    assert messages[7]["preview"] == "x" * 180
    assert "private tail" not in before.text and "body_text" not in before.text
    assert (await http.get("selection", params=dict(target, email_id=2))).status_code == 404
    async with sessions() as db:
        assert not any(await db.scalars(select(ArchivedFolderMembership.is_read)))
