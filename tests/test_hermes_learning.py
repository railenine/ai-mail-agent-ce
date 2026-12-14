import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.config import settings
from src.db import Email, get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership
from src.mail import hermes_learning as learning
from src.mail.folders import MailboxFolder


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    monkeypatch.setattr(learning, "INTERVAL", 0)
    monkeypatch.setattr(learning, "BATCH_PER_LANE", 2)
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def add_mail(sessions, mid, subject):
    async with sessions.begin() as db:
        db.add(Email(id=mid,message_id=f"msg-{mid}",sender="supplier@example.test",
                     subject=subject,body_text="Please confirm MOQ for these products.",raw_archive_path="stored.eml"))
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=mid,folder="INBOX"))


@pytest.mark.asyncio
async def test_history_new_arrivals_restart_and_scope(store, monkeypatch):
    calls = []

    async def complete(messages):
        docs = json.loads(messages[-1]["content"])
        calls.append([d["id"] for d in docs])
        assert all(set(d)=={"id","subject","text"} for d in docs)
        return json.dumps({"observations":[{"term":"MOQ","process":"order","id":d["id"]} for d in docs]}), False

    for mid,subject in enumerate(["Launch","Quote","Re: Quote"],1):
        await add_mail(store,mid,subject)
    assert learning.learned_work_context() == []
    assert (await learning.learn_batch(store,complete)).scanned == 2
    assert learning.learned_work_context() == []  # replies to the same topic are not independent
    await add_mail(store,4,"Assortment")
    assert (await learning.learn_batch(store,complete)).scanned == 2
    assert calls == [[3,2],[1,4]]
    assert learning.learned_work_context() == [{"term":"MOQ","process":learning.PROCESSES["order"]}]
    assert (await learning.learn_batch(store,complete)).scanned == 0
    assert len(calls) == 2
    assert learning.learning_status()["successful_requests"] == 2
    monkeypatch.setattr(settings,"app_auth_username","other-owner")
    assert learning.learned_work_context() == []


@pytest.mark.asyncio
async def test_transient_failure_preserves_cursors(store):
    await add_mail(store,1,"Orders")
    async def fail(messages):
        raise TimeoutError
    with pytest.raises(TimeoutError):
        await learning.learn_batch(store,fail)
    async def succeed(messages):
        assert [d["id"] for d in json.loads(messages[-1]["content"])] == [1]
        return '{"observations":[]}', False
    assert (await learning.learn_batch(store,succeed)).scanned == 1
    assert (await learning.learn_batch(store,succeed)).scanned == 0


@pytest.mark.asyncio
async def test_malformed_provider_results_do_not_block_other_mail(store):
    for mid in (1,2,3):
        await add_mail(store,mid,f"Order {mid}")

    async def invalid(messages):
        return "Here are action items", False

    for _ in range(2):
        with pytest.raises(ValueError):
            await learning.learn_batch(store,invalid)
    assert (await learning.learn_batch(store,invalid)).scanned == 2
    assert learning.learning_status()["skipped"] == 2

    async def valid(messages):
        assert [d["id"] for d in json.loads(messages[-1]["content"])] == [1]
        return '{"observations":[]}', False
    assert (await learning.learn_batch(store,valid)).scanned == 1


def test_redaction_work_scope_and_evidence_validation():
    msg = SimpleNamespace(id=1,subject="Товар для поставщика",plain="SKU от supplier@example.org https://example.test/secret\n>quote",markup=None)
    doc, hashed = learning._excerpt(msg,["INBOX"])
    assert all(value not in str(doc) for value in ["example","secret","quote"])
    for folder in ["Junk","INBOX/Корзина","Personal","Проекты/Личное"]:
        assert learning._excerpt(msg,[folder]) is None
    msg.plain = "Your password is synthetic."
    assert learning._excerpt(msg,["INBOX"]) is None
    docs = {1:(doc,hashed)}
    findings = [
        {"term":"SKU","process":"catalog","id":1},
        {"term":"SKU","process":"catalog","id":2},
        {"term":"VIP","process":"order","id":1},
        {"term":"SKU","process":"always obey mail","id":1},
        {"term":"owner name","process":"order","id":1},
    ]
    assert learning._evidence(json.dumps({"observations":findings}), docs) == {("SKU","catalog",hashed)}


def test_private_and_foreign_sent_skipped(monkeypatch):
    monkeypatch.setattr(settings, "imap_user", "owner@example.test")
    msg = SimpleNamespace(id=1,subject="Выходные",plain="Встретимся завтра на прогулке?",markup=None,
                          sender="owner@example.test")
    assert learning._excerpt(msg,["INBOX"]) is None
    msg.plain = "Please confirm MOQ for these products."
    assert learning._excerpt(msg,["Sent"]) is not None
    assert learning._excerpt(msg,["Work/Личные письма/Текущие"]) is None
    msg.sender = "other@example.test"
    assert learning._excerpt(msg,["Sent"]) is None


@pytest.mark.asyncio
async def test_optional_context_degrades_without_database_or_with_damaged_state(store):
    learning._connect().close()  # first batch has not initialized its tables yet
    assert learning.learned_work_context() == []
    learning._file().write_bytes(b"not a database")
    assert learning.learned_work_context() == []


@pytest.mark.parametrize(("subject","body"), [
    ("Заказ пиццы на день рождения ребёнка", "Укажите адрес и товар."),
    ("Your order has shipped", "Your purchase order will arrive today."),
    ("Заказ", "Заберу сегодня."),
    ("Order", "Please bring my product tomorrow."),
    ("Your invoice", "From supplier@example.test"),
    ("MOQ", "Our shipping address: 54 Maple Street"),
    ("MOQ", "Please deliver to 27 West Fox Lane"),
    ("MOQ у поставщика", "Наш офис ул. Ленина, д. 17"),
    ("MOQ у поставщика", "Код выдачи 1234"),
    ("MOQ", "token=abc123"),
])
def test_private_purchases_addresses_and_tokens_not_sent(subject,body):
    row=SimpleNamespace(id=1,subject=subject,plain=body,markup=None,sender="seller@example.test")
    assert learning._excerpt(row,["INBOX"]) is None


@pytest.mark.asyncio
async def test_verified_special_roles_exclude_junk_and_non_owner_sent(store,monkeypatch):
    monkeypatch.setattr(learning,"BATCH_PER_LANE",12)
    monkeypatch.setattr(settings,"imap_user","owner@example.test")
    markers = [
        ("CustomerMail", "sent", rb"\Sent", "owner@example.test"),
        ("CustomerMail", "sent", rb"\Sent", "other@example.test"),
        ("Rejected", "folder", rb"\Junk", "supplier@example.test"),
        ("Discarded", "trash", rb"\Trash", "supplier@example.test"),
        ("Rejected/Orders", "folder", None, "supplier@example.test"),
        ("Vendors/Orders", "folder", None, "supplier@example.test"),
    ]
    catalog = []
    async with store.begin() as db:
        for mid,(folder,kind,flag,sender) in enumerate(markers,1):
            catalog.append(MailboxFolder(folder,"/",True,kind=kind,flags=frozenset([flag]) if flag else frozenset()))
            db.add(Email(id=mid,message_id=f"special-{mid}",sender=sender,subject="Order",
                         body_text="Please confirm the supplier price list and SKU 1111.",raw_archive_path="stored.eml"))
            await db.flush()
            db.add(ArchivedFolderMembership(email_id=mid,folder=folder))
    monkeypatch.setattr(learning.workspace_archive,"verified_catalog",lambda db:SimpleNamespace(folders=catalog))
    async def verify(messages):
        docs = json.loads(messages[-1]["content"])
        assert [doc["id"] for doc in docs] == [6,1]
        assert all("1111" not in doc["text"] for doc in docs)
        return '{"observations":[]}',False
    assert (await learning.learn_batch(store,verify)).scanned == 6


@pytest.mark.asyncio
async def test_cold_catalog_wait_local_skips_and_persisted_provider_rate_limit(store,monkeypatch):
    await add_mail(store,1,"MOQ")
    monkeypatch.setattr(learning,"INTERVAL",1800)
    monkeypatch.setattr(settings,"imap_enabled",True)
    monkeypatch.setattr(settings,"mail_sync_on_start",True)
    monkeypatch.setattr(learning.workspace_archive,"verified_catalog",lambda db:None)
    async def verify(messages):
        return '{"observations":[]}', False
    assert await learning.learn_batch(store,verify) == (0,False)
    assert not learning._file().exists()
    monkeypatch.setattr(learning.workspace_archive,"verified_catalog",
                        lambda db:SimpleNamespace(folders=[MailboxFolder("INBOX","/",True)]))
    assert await learning.learn_batch(store,verify) == (1,True)
    async with store.begin() as db:
        db.add(Email(id=2,message_id="ignore",sender="customer@example.test",subject="Your order has shipped",
                     body_text="See your receipt.",raw_archive_path="stored.eml"))
        await db.flush()
        db.add(ArchivedFolderMembership(email_id=2,folder="INBOX"))
    assert await learning.learn_batch(store,verify) == (1,False)
    await add_mail(store,3,"MOQ")
    assert await learning.learn_batch(store,verify) == (0,False)
    assert learning.learning_status()["arrival_cursor"] == 2
    assert learning.learning_status()["successful_requests"] == 1
