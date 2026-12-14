from types import SimpleNamespace

from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace_read
from test_archive_first_workspace import panel


async def test_filter_finds_retained_unread_before_paging_and_opens_exact_member(panel, monkeypatch):
    mail, sync, state, http, calls, engine = panel
    mail.add("INBOX", 1, "old", 0)
    mail.add("INBOX", 2, "reply", 1, refs=("old",), unread=False)
    mail.add("Filed", 3, "foreign", 2, refs=("old",))
    mail.add("INBOX", 4, "other", 3, unread=False)
    mail.add("Filed", 5, "unread-elsewhere", 4, refs=("other",))
    for uid in range(10, 65):
        mail.add("INBOX", uid, f"separate-{uid}", uid, unread=False)
    await sync()
    del mail.messages["INBOX"][1]
    await sync()
    monkeypatch.setattr(workspace_read, "workspace_archive", state)
    params = {"path": "INBOX", "archive_first": "true"}
    normal = (await http.get("folders/threads", params=params)).json()
    assert normal["has_more"]
    params["unread_only"] = "true"
    response = await http.get("folders/threads", params=params)
    assert response.status_code == 200, response.text
    results = response.json()
    row, = results["threads"]
    assert row["subject"] == "Synthetic old" and row["unread"]
    assert results["total"] == results["scanned"] == 1
    assert not results["has_more"]
    detail = await http.get("archive/thread", params={"path": "INBOX", "email_id": row["archive_id"]})
    assert detail.status_code == 200, detail.text
    items = {m["subject"]: m for m in detail.json()["messages"]}
    old, reply, foreign = [items[f"Synthetic {name}"] for name in ("old", "reply", "foreign")]
    assert row["archive_id"] == old["archive_id"] and old["uid"] is None
    assert row["group_anchor_id"] == reply["archive_id"]
    assert set(row["archive_ids"]) == {old["archive_id"], reply["archive_id"]}
    assert foreign["unread"] and row["message_count"] == 3
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        opened = await workspace_read.mark_opened_message(
            workspace_read.ArchiveRead(archive_id=old["archive_id"], folder="INBOX"),
            SimpleNamespace(state=SimpleNamespace(panel_cookie_authenticated=True)), db,
        )
    assert opened == {"is_read": True, "imap": "archive_only"}
    assert (await http.get("folders/threads", params=params)).json()["threads"] == []
    normal = await http.get("folders/threads", params={"path": "INBOX", "archive_first": "true", "offset": 50})
    row = next(item for item in normal.json()["threads"] if old["archive_id"] in item["archive_ids"])
    assert not row["unread"]
    assert (await http.get("folders/threads", params={**params, "path": "Filed"})).json()["total"] == 2
    assert not calls
