from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import get_db, get_engine, init_db
from src.db.archive_models import EmailMailbox
from src.db.models import Email
from src.mail.agent_folders import folder_matches, rule_matches
from src.main import app

BASE = "/api/workspace/agent-folders"


def row(**values):
    defaults = {"sender": "", "recipients": [], "subject": "", "body_text": ""}
    return SimpleNamespace(**{**defaults, **values})


def test_rule_matches_sender_recipient_subject_and_text():
    message = row(sender="Анна <anna@factory.test>", recipients=["Ivan <ivan@me.test>"],
                  subject="Заказ №5", body_text="Отгрузка в пятницу")
    assert rule_matches(message, {"field": "sender", "operator": "equals", "value": "ANNA@factory.test"})
    assert rule_matches(message, {"field": "sender", "operator": "contains", "value": "factory.test"})
    assert not rule_matches(message, {"field": "sender", "operator": "equals", "value": "factory.test"})
    assert rule_matches(message, {"field": "recipient", "operator": "equals", "value": "ivan@me.test"})
    assert rule_matches(message, {"field": "subject", "operator": "contains", "value": "заказ"})
    assert rule_matches(message, {"field": "text", "operator": "contains", "value": "ПЯТНИЦУ"})
    assert not rule_matches(message, {"field": "subject", "operator": "contains", "value": "  "})


def test_rule_matches_tolerates_missing_sender_and_recipients():
    message = row(sender=None, recipients=None, subject=None, body_text=None)
    for field in ("sender", "recipient", "subject", "text"):
        assert not rule_matches(message, {"field": field, "operator": "contains", "value": "x"})


def test_folder_matches_combines_rules_with_all_or_any():
    message = row(sender="a@factory.test", subject="Заказ")
    hit = {"field": "sender", "operator": "contains", "value": "factory"}
    miss = {"field": "subject", "operator": "contains", "value": "счёт"}
    assert folder_matches(message, "any", [hit, miss])
    assert not folder_matches(message, "all", [hit, miss])
    assert not folder_matches(message, "any", [])


@pytest_asyncio.fixture
async def archive(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session
            await session.commit()

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    try:
        await init_db(engine)
        now = datetime.now(UTC)
        async with sessions() as db:
            letters = [
                ("<a@test>", "Заказ 1", "Фабрика <a@factory.test>", ["<a@test>"], "Фабрика", 1),
                ("<b@test>", "Re: Заказ 1", "me@mine.test", ["<a@test>", "<b@test>"], "Sent", 1),
                ("<c@test>", "Счёт", "billing@other.test", ["<c@test>"], "INBOX", 1),
            ]
            for message_id, subject, sender, identifiers, folder, uid in letters:
                email = Email(message_id=message_id, subject=subject, sender=sender,
                              recipients=["me@mine.test"], imap_identifiers=identifiers, is_read=True)
                db.add(EmailMailbox(email=email, folder=folder, uid=uid, uid_validity=7, is_read=True, last_seen_at=now))
            await db.commit()
        yield sessions
    finally:
        await engine.dispose()


def client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost",
        headers={"sec-fetch-site": "same-origin"},
    )


SENDER_RULE = {"field": "sender", "operator": "contains", "value": "a@factory.test"}


@pytest.mark.asyncio
async def test_folder_shows_whole_branch_with_real_imap_folder_of_each_letter(archive):
    async with client() as http:
        created = await http.post(BASE, json={"name": "Фабрика", "match": "any", "filters": [SENDER_RULE]})
        assert created.status_code == 201
        folder_id = created.json()["id"]

        listing = (await http.get(f"{BASE}/{folder_id}/threads")).json()
        assert listing["total"] == 1 and listing["threads"][0]["message_count"] == 2

        anchor = listing["threads"][0]["anchor_id"]
        opened = await http.get(f"{BASE}/{folder_id}/threads/{anchor}/messages")
        assert opened.status_code == 200
        assert {m["folder"] for m in opened.json()["messages"]} == {"Фабрика", "Sent"}


@pytest.mark.asyncio
async def test_preview_counts_matching_letters_and_branches(archive):
    async with client() as http:
        found = (await http.post(f"{BASE}/preview", json={"match": "any", "filters": [SENDER_RULE]})).json()
        assert found == {"messages": 1, "threads": 1}
        both = [SENDER_RULE, {"field": "sender", "operator": "contains", "value": "other.test"}]
        assert (await http.post(f"{BASE}/preview", json={"match": "any", "filters": both})).json() == {"messages": 2, "threads": 2}
        assert (await http.post(f"{BASE}/preview", json={"match": "all", "filters": both})).json() == {"messages": 0, "threads": 0}


@pytest.mark.asyncio
async def test_folder_validation_duplicates_and_imap_create_is_refused(archive):
    async with client() as http:
        body = {"name": "Фабрика", "match": "any", "filters": [SENDER_RULE]}
        assert (await http.post(BASE, json=body)).status_code == 201
        assert (await http.post(BASE, json=body)).status_code == 409
        assert (await http.post(BASE, json={**body, "name": "Другая", "create_in_imap": True})).status_code == 501
        assert (await http.post(BASE, json={**body, "name": "X", "filters": []})).status_code == 422
        bad_rule = {"field": "bcc", "operator": "contains", "value": "x"}
        assert (await http.post(BASE, json={**body, "name": "Y", "filters": [bad_rule]})).status_code == 422
        assert (await http.post(BASE, json={**body, "name": "Z", "filters": [{**SENDER_RULE, "value": "  "}]})).status_code == 422
        assert [f["name"] for f in (await http.get(BASE)).json()] == ["Фабрика"]


@pytest.mark.asyncio
async def test_folder_can_be_edited_and_deleted_without_touching_letters(archive):
    async with client() as http:
        folder_id = (await http.post(BASE, json={"name": "Фабрика", "match": "any", "filters": [SENDER_RULE]})).json()["id"]
        other = {"field": "sender", "operator": "contains", "value": "other.test"}
        edited = await http.put(f"{BASE}/{folder_id}", json={"name": "Счета", "match": "any", "filters": [other]})
        assert edited.status_code == 200 and edited.json()["name"] == "Счета"
        assert (await http.get(f"{BASE}/{folder_id}/threads")).json()["total"] == 1
        assert (await http.delete(f"{BASE}/{folder_id}")).status_code == 204
        assert (await http.get(f"{BASE}/{folder_id}/threads")).status_code == 404
        assert (await http.post(f"{BASE}/preview", json={"match": "any", "filters": [SENDER_RULE]})).json()["messages"] == 1


@pytest.mark.asyncio
async def test_nested_folders_with_parent_id(archive):
    async with client() as http:
        parent = (await http.post(BASE, json={"name": "Родитель", "match": "any", "filters": [SENDER_RULE]})).json()
        assert parent["parent_id"] is None
        child = (await http.post(BASE, json={"name": "Потомок", "match": "any", "parent_id": parent["id"],
                                             "filters": [SENDER_RULE]})).json()
        assert child["parent_id"] == parent["id"]
        folders = (await http.get(BASE)).json()
        assert any(f["id"] == parent["id"] and f["parent_id"] is None for f in folders)
        assert any(f["id"] == child["id"] and f["parent_id"] == parent["id"] for f in folders)


@pytest.mark.asyncio
async def test_parent_cycle_detection(archive):
    async with client() as http:
        f1 = (await http.post(BASE, json={"name": "А", "match": "any", "filters": [SENDER_RULE]})).json()
        f2 = (await http.post(BASE, json={"name": "Б", "match": "any", "parent_id": f1["id"], "filters": [SENDER_RULE]})).json()
        # Попытка сделать f1 потомком f2 (цикл)
        response = await http.put(f"{BASE}/{f1['id']}", json={"name": "А", "match": "any", "parent_id": f2["id"], "filters": [SENDER_RULE]})
        assert response.status_code == 400 and "cycle" in response.json()["detail"].lower()
        # Попытка сделать папку своим родителем
        response = await http.put(f"{BASE}/{f1['id']}", json={"name": "А", "match": "any", "parent_id": f1["id"], "filters": [SENDER_RULE]})
        assert response.status_code == 400 and "own parent" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_nonexistent_parent_rejected(archive):
    async with client() as http:
        response = await http.post(BASE, json={"name": "X", "match": "any", "parent_id": 99999, "filters": [SENDER_RULE]})
        assert response.status_code == 404 and "not found" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_cascade_delete_children(archive):
    """При удалении родительской папки все потомки удаляются каскадно"""
    async with client() as http:
        # Создаём иерархию: Родитель → Ребёнок → Внук
        parent = (await http.post(BASE, json={"name": "Родитель", "match": "any", "filters": [SENDER_RULE]})).json()
        child = (await http.post(BASE, json={"name": "Ребёнок", "match": "any", "parent_id": parent["id"], "filters": [SENDER_RULE]})).json()
        grandchild = (await http.post(BASE, json={"name": "Внук", "match": "any", "parent_id": child["id"], "filters": [SENDER_RULE]})).json()
        
        # Проверяем, что все созданы
        folders = (await http.get(BASE)).json()
        assert len(folders) == 3
        ids = {f["id"] for f in folders}
        assert {parent["id"], child["id"], grandchild["id"]} == ids
        
        # Удаляем родителя
        response = await http.delete(f"{BASE}/{parent['id']}")
        assert response.status_code == 204
        
        # Проверяем, что все потомки удалены каскадно
        folders = (await http.get(BASE)).json()
        assert len(folders) == 0


@pytest.mark.asyncio
async def test_flatten_threads_shows_individual_messages(archive):
    """При flatten_threads=True письма показываются без группировки, по одному"""
    async with client() as http:
        # Без flatten_threads: папка «Фабрика» показывает ветку с двумя письмами
        grouped = (await http.post(BASE, json={
            "name": "Фабрика с ветками", "match": "any", "flatten_threads": False, "filters": [SENDER_RULE]
        })).json()
        threads_grouped = (await http.get(f"{BASE}/{grouped['id']}/threads")).json()
        assert threads_grouped["total"] == 1 and threads_grouped["threads"][0]["message_count"] == 2
        
        # С flatten_threads: только письма, которые сами подходят под фильтр (ответ из Sent не входит)
        flattened = (await http.post(BASE, json={
            "name": "Фабрика без веток", "match": "any", "flatten_threads": True, "filters": [SENDER_RULE]
        })).json()
        threads_flat = (await http.get(f"{BASE}/{flattened['id']}/threads")).json()
        assert threads_flat["total"] == 1
        assert len(threads_flat["threads"]) == 1
        item = threads_flat["threads"][0]
        assert item["subject"] == "Заказ 1" and "a@factory.test" in item["sender"]
        assert item["message_count"] == 1

        # Подходящее письмо открывается и содержит ровно одно сообщение
        matched_id = item["anchor_id"]
        opened = await http.get(f"{BASE}/{flattened['id']}/threads/{matched_id}/messages")
        assert opened.status_code == 200
        assert len(opened.json()["messages"]) == 1

        # Неподходящий ответ "<b@test>" через flatten-папку недоступен
        async with archive() as db:
            reply_id = await db.scalar(select(Email.id).where(Email.message_id == "<b@test>"))
        assert reply_id is not None and reply_id != matched_id
        missing = await http.get(f"{BASE}/{flattened['id']}/threads/{reply_id}/messages")
        assert missing.status_code == 404

        assert item["follow_up_revision"] == threads_grouped["threads"][0]["follow_up_revision"] == ""

        async def revision(folder):
            page = await http.get(f"{BASE}/{folder['id']}/threads")
            return page.json()["threads"][0]["follow_up_revision"]

        reply_flag = f"/api/emails/{reply_id}/follow-up"
        assert (await http.patch(reply_flag, json={"follow_up": "todo"})).status_code == 200
        todo = await revision(grouped)
        assert todo and await revision(flattened) == ""
        await http.patch(reply_flag, json={"follow_up": "done"})
        assert await revision(grouped) != todo
        await http.patch(reply_flag, json={"follow_up": None})
        assert await revision(grouped) == ""
        await http.patch(f"/api/emails/{matched_id}/follow-up", json={"follow_up": "in_progress"})
        assert await revision(flattened) == await revision(grouped) != ""
