from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api.physical_folders import PhysicalFolderCreate, create_archive
from src.api import workspace
from src.config import settings
from src.db import get_engine, init_db
from src.db.archive_models import ArchivedFolderMembership, PhysicalArchiveFolder
from src.db.models import Email
from sqlalchemy import select
from fastapi import HTTPException
from src.mail.archive_workspace import workspace_archive
from src.mail.folders import MailboxFolder, parse_folders
from src.mail.imap_client import IMAPClient
from src.mail.physical_folders import FolderProblem, component, wire_component
from test_archive_first_workspace import panel  # noqa: F401


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    monkeypatch.setattr(settings, "imap_enabled", False)
    monkeypatch.setattr(settings, "mail_sync_on_start", False)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        workspace_archive.invalidate()
        await engine.dispose()


@pytest.mark.asyncio
async def test_empty_offline_archive_tree_survives_restart(db):
    async def create(name, parent=None):
        return await create_archive(db, PhysicalFolderCreate(source="archive", name=name, parent=parent))
    top, created = await create("Личный архив")
    assert created
    child, created = await create("Партии", top.path)
    assert created and child.path == "Личный архив/Партии"
    assert (await create("Партии", top.path))[1] is False
    with pytest.raises(FolderProblem):
        await create("Без родителя", "Удалённая папка")
    workspace_archive.invalidate()
    catalog = await workspace.list_imap_folders(db=db, archive_first=True)
    assert {f.path for f in catalog.folders} == {top.path, child.path}
    assert all(f.archive_ready and f.archive_only and f.archive_move_target and not f.move_target for f in catalog.folders)
    listing = await workspace.list_imap_threads(path=child.path, offset=0, q="", live_only=False, db=db, archive_first=True)
    assert listing.archived and listing.total == 0


@pytest.mark.parametrize("name", ["", "..", "  ", "состав/заказ", "a\x00b", " заказ", "name\r\nline"])
def test_invalid_component(name):
    with pytest.raises(FolderProblem):
        component(name, "/")


@pytest.mark.asyncio
async def test_imap_create_verifies_unicode_wire_name_and_retries():
    root = MailboxFolder("Inbox", ".", True, b"INBOX")
    parent = MailboxFolder("Грузы", ".", False, wire_component("Грузы"))
    name = 'Склад & "палеты"'
    wire = parent.wire_name + b"." + wire_component(name)
    child = MailboxFolder("Грузы." + name, ".", True, wire)
    response = SimpleNamespace(result="OK")
    protocol = SimpleNamespace(capabilities={"IMAP4REV1"}, simple_command=AsyncMock(return_value=response))
    fake = SimpleNamespace(client=SimpleNamespace(protocol=protocol),
                           list_reader_folders=AsyncMock(side_effect=[(False,[root,parent]),(False,[root,parent,child]),
                                                                     (False,[root,parent,child])]))
    async def connected(coro):
        return await coro
    fake._while_connected = connected
    assert parse_folders([b'() "." '+child.quoted_name().encode()])[0].path == child.path
    assert (await IMAPClient.create_listed_folder(fake, name, parent.path, set())) == (child, True)
    assert (await IMAPClient.create_listed_folder(fake, name, parent.path, set())) == (child, False)
    protocol.simple_command.assert_awaited_once_with("CREATE", child.quoted_name())


@pytest.mark.asyncio
async def test_create_requires_a_confirmed_destination_and_eligible_parent():
    parent = MailboxFolder("Flat", None, True, b"Flat")
    fake = SimpleNamespace(list_reader_folders=AsyncMock(return_value=(False,[parent])))
    with pytest.raises(FolderProblem, match="parent_cannot_have_children"):
        await IMAPClient.create_listed_folder(fake, "Child", "Flat", set())


@pytest.mark.asyncio
async def test_external_collision_preserves_archive_and_resumes_after_rename(panel, monkeypatch):
    mailbox, scan, _, http, _, engine = panel
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    mailbox.add("INBOX", 1, "kept", 1)
    await scan()
    async with sessions() as session:
        original = await session.scalar(select(Email.id).where(Email.message_id=="<kept@example.test>"))
        session.add(PhysicalArchiveFolder(path="OnlyLocal", delimiter="/"))
        session.add(ArchivedFolderMembership(folder="OnlyLocal", email_id=original))
        await session.commit()
    mailbox.messages["OnlyLocal"] = {}
    mailbox.epochs["OnlyLocal"] = 20
    mailbox.add("OnlyLocal", 1, "external", 2)
    await scan()
    catalog = (await http.get("folders",params={"archive_first":True})).json()
    clash = next(f for f in catalog["folders"] if f["path"]=="OnlyLocal")
    assert clash["folder_conflict"] and not clash["move_target"] and not clash["archive_move_target"]
    assert not clash["archive_only"] and catalog["archive"]["state"] == "folder_conflict"
    async with sessions() as session:
        assert await session.scalar(select(Email.id).where(Email.message_id=="<external@example.test>")) is None
        assert list(await session.scalars(select(ArchivedFolderMembership.email_id).where(
            ArchivedFolderMembership.folder=="OnlyLocal"))) == [original]
        with pytest.raises(HTTPException) as unavailable:
            await workspace.require_server_move_paths(session, {"OnlyLocal"})
        assert unavailable.value.status_code == 409
    # Explicit live mode still takes the existing server reader, not the retained archive.
    live = AsyncMock(return_value=workspace.FolderThreads(uid_validity=20,total=1,scanned=1,has_more=False,threads=[]))
    monkeypatch.setattr(workspace, "_list_live_imap_threads", live)
    page = await http.get("folders/threads",params={"path":"OnlyLocal","archive_first":True,"live_only":True})
    assert page.status_code == 200 and page.json()["uid_validity"] == 20
    live.assert_awaited_once()
    mailbox.messages["RemoteRenamed"] = mailbox.messages.pop("OnlyLocal")
    mailbox.epochs["RemoteRenamed"] = mailbox.epochs.pop("OnlyLocal")
    await scan()
    catalog = (await http.get("folders",params={"archive_first":True})).json()
    clash = next(f for f in catalog["folders"] if f["path"]=="OnlyLocal")
    assert not clash["folder_conflict"] and clash["archive_only"] and clash["archive_move_target"]
    assert catalog["archive"]["state"] == "ready"
    async with sessions() as session:
        imported = await session.scalar(select(Email.id).where(Email.message_id=="<external@example.test>"))
        assert imported and await session.get(ArchivedFolderMembership,(imported,"RemoteRenamed"))
        assert await session.get(ArchivedFolderMembership,(original,"OnlyLocal"))
