from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from types import SimpleNamespace
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import agent_folders, archive_assist, panel_login, workspace
from src.config import settings
from src.db import AgentFolder, ArchivedFolderMembership, Email, get_db, get_engine, init_db
from src.mail.archive_workspace import workspace_archive
from src.db.archive_models import PhysicalArchiveFolder
from src.mail.folders import MailboxFolder
from src.mail.conditional_threads import condition_matches
from src.mail import conditional_threads


def test_exact_text_matches_only_the_body():
    row = SimpleNamespace(subject="Тема", body_text="РАЗГРУЗКА\r\n")
    assert condition_matches(row, {"field":"text", "operator":"equals", "value":"разгрузка"})
    assert not condition_matches(row, condition("text", "Тема"))


def test_virtual_branch_revision_detects_replaced_member_with_the_same_anchor_and_size():
    def row(i):
        return SimpleNamespace(id=i, is_read=False, follow_up=None, is_favorite=False, is_important=False)
    config = SimpleNamespace(revision=1)
    assert agent_folders.branch_revision(config, [row(3), row(2)]) != agent_folders.branch_revision(config, [row(3), row(1)])


@pytest.mark.asyncio
async def test_exact_visible_html_fallback_and_partial_preview(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(conditional_threads, "HTML_CHARS", 150)
    async with sessions() as db:
        for i, plain, html in [
            (1, "", "<p>За<strong>яв</strong>ка &amp; счёт</p><script>скрыто</script>"),
            (2, None, '<style>Заявка &amp; счёт</style><img alt="Заявка &amp; счёт"><p>Другое</p>'),
            (3, "Другое", "<p>Заявка &amp; счёт</p>"),
            (4, None, "<p>Заявка &amp; счёт</p>" + " " * 200),
        ]:
            db.add(Email(id=i, message_id=f"<html-{i}@test>", sender=f"owner{i}@example.test",
                         subject=f"HTML {i}", body_text=plain, body_html=html, raw_archive_path=f"{i}.eml"))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=i, folder="HTML"))
        await db.commit()
    body = {"mode":"rules", "revision":0, "rules":[{"name":"Заявки", "match":"all",
            "filters":[{"field":"text", "operator":"equals", "value":"заявка & счёт"}]}]}
    target = {"path":"HTML"}
    preview = (await http.post("folder-threading/preview",params=target,json=body)).json()
    assert preview["groups"] == [{"name":"Заявки","messages":1,"threads":1}]
    assert preview["unreadable_html"] == 1
    assert (await http.put("folder-threading",params=target,json=body)).status_code == 200
    listing = (await http.get("folders/threads",params={**target,"archive_first":"true"})).json()
    label, = (r for r in listing["threads"] if r["subject"] == "Заявки")
    assert label["archive_id"] == 1
from src.main import app


@pytest_asyncio.fixture
async def panel(tmp_path, monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    async def session():
        async with sessions() as db:
            yield db
    workspace_archive.invalidate()
    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=True))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost/api/workspace/",
                                     headers={"Sec-Fetch-Site":"same-origin"}) as http:
            yield http, sessions
    finally:
        workspace_archive.invalidate()
        await engine.dispose()


def condition(field, value):
    return {"field":field, "operator":"contains", "value":value}


RULES = [{"name":"Счета", "match":"all", "filters":[condition("subject","счёт"), condition("sender","@partner")]},
         {"name":"Договор", "match":"any", "filters":[condition("recipient","buyer"), condition("text","основание")]}]


async def seed(db, count=20):
    for i in range(1, count + 1):
        subject = f"Счёт #{i}" if i < 16 else f"Delivery #{i}"
        row = Email(id=i, message_id=f"<{i}@test>", sender=f"author{i}@partner.test",
                    recipients=["buyer@example.test"] if i < 18 else [], subject=subject,
                    body_text="основание" if i == 18 else "совпадение",
                    received_at=datetime(2026,1,1,tzinfo=UTC)+timedelta(days=i), raw_archive_path=f"{i}.eml")
        db.add(row)
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=i, folder="Закупки" if i % 2 else "Отправленные"))
    await db.commit()


@pytest.mark.asyncio
async def test_ordered_rules_preview_cross_folder_open_paging_and_actions(panel, monkeypatch):
    http, sessions = panel
    async with sessions() as db:
        await seed(db)
    target = {"path":"Закупки"}
    get_list = {**target, "archive_first":"true"}
    assert (await http.get("folder-threading", params=target)).json()["revision"] == 0
    body = {"mode":"rules", "rules":RULES, "revision":0}
    simulated = (await http.post("folder-threading/preview", params=target, json=body)).json()
    assert simulated["groups"] == [{"name":"Счета","messages":15,"threads":1}, {"name":"Договор","messages":3,"threads":1}]
    assert (await http.get("folder-threading",params=target)).json()["mode"] == "normal"
    saved = await http.put("folder-threading",params=target,json=body)
    assert saved.status_code == 200 and saved.json()["revision"] == 1
    assert (await http.put("folder-threading",params=target,json=body)).status_code == 409
    listing = (await http.get("folders/threads",params=get_list)).json()
    assert listing["grouping_applied"] and listing["total"] == simulated["thread_count"] == 3
    assert sorted(t["message_count"] for t in listing["threads"]) == [1,3,15]
    bill = next(t for t in listing["threads"] if t["subject"] == "Счета")
    assert bill["archive_id"] == 15
    q = {**target, "email_id":7}
    detail = (await http.get("archive/thread",params=q)).json()
    assert detail["archive_revision"] == bill["archive_revision"] and detail["thread_subject"] == "Счета"
    first = {m["archive_id"] for m in detail["messages"]}
    assert 7 in first and len(first) == 12 and detail["message_count"] == 15
    async with sessions() as db:
        ids, _ = await archive_assist.member_ids(db, 2, archive_assist.Assistance(
            action="summary", thread_anchor=7, folder_path="Закупки"))
        assert set(ids) == set(range(1,16))
    rest = (await http.get("archive/thread",params={**q, "cursor":detail["next_cursor"]})).json()
    assert not rest["next_cursor"] and first | {m["archive_id"] for m in rest["messages"]} == set(range(1,16))
    other = (await http.get("folders/threads",params={**get_list,"path":"Отправленные"})).json()
    assert other["total"] == 10 and all(t["message_count"] == 1 for t in other["threads"])
    changed = {**body,"revision":1,"rules":list(reversed(RULES))}
    assert (await http.put("folder-threading",params=target,json=changed)).status_code == 200
    assert (await http.get("archive/thread",params={**q,"cursor":detail["next_cursor"]})).status_code == 409
    new = (await http.get("folders/threads",params=get_list)).json()
    assert next(t for t in new["threads"] if t["subject"] == "Договор")["message_count"] == 18
    monkeypatch.setattr(workspace, "_list_live_imap_threads", AsyncMock(return_value=workspace.FolderThreads(
        uid_validity=55,total=0,scanned=0,threads=[],has_more=False)))
    assert (await http.get("folders/threads",params={**target,"live_only":"true"})).json()["grouping_applied"] is False


@pytest.mark.asyncio
async def test_agent_membership_search_and_independent_presentation(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 7)
        agent = AgentFolder(name="Два отправителя",match="any",filters=[condition("sender","author1@"),condition("sender","author2@")])
        db.add(agent)
        await db.commit()
        aid = agent.id
    target = {"agent_folder_id":aid}
    rules = {"mode":"rules", "revision":0, "rules":[RULES[0]]}
    assert (await http.put("folder-threading",params=target,json=rules)).status_code == 200
    preview = (await http.post("folder-threading/preview",params=target,json=rules)).json()
    assert preview["total_messages"] == 2 and preview["thread_count"] == 1
    listed = (await http.get(f"agent-folders/{aid}/threads")).json()
    branch, = listed["threads"]
    assert branch["subject"] == "Счета" and branch["message_count"] == 2
    opened = (await http.get(f"agent-folders/{aid}/threads/1/messages")).json()
    assert {m["archive_id"] for m in opened["messages"]} == {1,2}
    search = await http.post("search",json={"source":"archive","scope":"folder","agent_folder_id":aid,"q":"Счёт"})
    assert {m["archive_id"] for m in search.json()["results"]} == {1,2}
    assert (await http.put("folder-threading",params=target,json={"revision":1,"mode":"separate","rules":[]})).status_code == 200
    assert (await http.get(f"agent-folders/{aid}/threads")).json()["total"] == 2


@pytest.mark.asyncio
async def test_accept_known_empty_folders_reject_unknown_and_name_collisions(panel, monkeypatch):
    http, sessions = panel
    monkeypatch.setattr(settings, "imap_enabled", False)
    rules = {"mode":"rules","revision":0,"rules":RULES}
    async with sessions() as db:
        db.add(PhysicalArchiveFolder(path="Только архив", delimiter="/"))
        await db.commit()
        workspace_archive.remember_imap_creation(db, MailboxFolder("Новая IMAP", "/", True))
    for path in ["Только архив", "Новая IMAP"]:
        assert (await http.put("folder-threading",params={"path":path},json=rules)).status_code == 200
        preview = await http.post("folder-threading/preview",params={"path":path},json=rules)
        assert preview.status_code == 200 and preview.json()["thread_count"] == 0
    assert (await http.put("folder-threading",params={"path":"Нет папки"},json=rules)).status_code == 404
    async with sessions() as db:
        workspace_archive.remember_imap_creation(db, MailboxFolder("Только архив", "/", True))
    assert (await http.get("folder-threading",params={"path":"Только архив"})).status_code == 409
    async with sessions() as db:
        db.add(PhysicalArchiveFolder(path="Внешняя коллизия", delimiter="/", folder_conflict=True))
        await db.commit()
    assert (await http.get("folder-threading",params={"path":"Внешняя коллизия"})).status_code == 409


@pytest.mark.asyncio
async def test_physical_and_virtual_pages_follow_direction_with_exact_anchor(panel):
    http, sessions = panel
    async with sessions() as db:
        await seed(db, 35)
        # Reverse several timestamps and include ties so ordering by plain ID cannot pass.
        dates = {}
        for i in range(1, 36):
            item = await db.get(Email, i)
            dates[i] = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=(i * 13) % 17)
            item.received_at = dates[i]
        agent = AgentFolder(name="Все поставщики", match="all", filters=[condition("sender","@partner")])
        db.add(agent)
        await db.commit()
        aid = agent.id
    config = {"mode":"rules", "revision":0, "rules":[{"name":"Общая ветка", "match":"all",
              "filters":[condition("sender","@partner")]}]}
    for target, route, params in [
        ({"path":"Закупки"}, "archive/thread", {"path":"Закупки", "email_id":7}),
        ({"agent_folder_id":aid}, f"agent-folders/{aid}/threads/7/messages", {}),
    ]:
        assert (await http.put("folder-threading",params=target,json=config)).status_code == 200
        for order, opposite in [("newest","oldest"),("oldest","newest")]:
            canonical = sorted(dates, key=lambda i:(dates[i],i), reverse=order == "newest")
            anchor = 7
            expected = canonical.copy()
            if anchor not in expected[:12]:
                expected.remove(anchor)
                expected.insert(11, anchor)
            first = (await http.get(route,params={**params,"order":order})).json()
            received = [m["archive_id"] for m in first["messages"]]
            assert received == expected[:12] and anchor in received and first["page_order"] == order
            cursor = first["next_cursor"]
            assert (await http.get(route,params={**params,"order":opposite,"cursor":cursor})).status_code == 409
            while cursor:
                page = (await http.get(route,params={**params,"order":order,"cursor":cursor})).json()
                received.extend(m["archive_id"] for m in page["messages"])
                cursor = page["next_cursor"]
            assert received == expected and received.count(anchor) == 1
