"""D19 folder and date choices control every automatic source, independently of IMAP browsing."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.api.workspace import verified_imap_unread_counts
from src.config import settings
from src.mail import draft_worker
from src.mail.import_policy import ImportPolicy, read_import_policy, save_import_policy
from src.mail.monitor import EmailMonitor
from test_archive_first_workspace import panel  # noqa: F401


def test_private_selection_roundtrip_and_legacy_default(tmp_path, monkeypatch):
    assert read_import_policy(tmp_path) is None
    with monkeypatch.context() as patch:
        patch.setattr(settings, "app_setup_key", SecretStr("a" * 64))
        assert read_import_policy(tmp_path) == ImportPolicy(folders=[], drafts=False)
    selected = ImportPolicy(folders=["Проекты/Заказы"], drafts=False, since=date(2026, 1, 3))
    save_import_policy(tmp_path, selected)
    assert read_import_policy(tmp_path) == selected
    with monkeypatch.context() as patch:
        patch.setattr(settings, "imap_user", "other@example.test")
        assert read_import_policy(tmp_path) is None
    for fields in ({"folders": ["a", "a"]}, {"folders": ["a\nb"]}, {"keep_archive": False}):
        with pytest.raises(ValidationError):
            ImportPolicy.model_validate({**selected.model_dump(), **fields})
    next(tmp_path.glob(".import-*")).write_text("{}", encoding="utf-8")
    with pytest.raises(ValidationError):
        read_import_policy(tmp_path)


@pytest.mark.asyncio
async def test_nested_selection_import_window_and_retention(panel, tmp_path):
    mail, sync, state, http, calls, engine = panel
    folder = "INBOX/Заказы"
    mail.messages[folder] = {}
    mail.epochs[folder] = 15
    mail.add("INBOX", 1, "parent", 7)
    mail.add("Filed", 1, "other", 7)
    mail.add(folder, 1, "old", 6, receipt_day=1)
    mail.add(folder, 2, "boundary", 1, receipt_day=2)
    mail.fetch_folder_messages_full = AsyncMock(wraps=mail.fetch_folder_messages_full)
    policy = ImportPolicy(folders=[folder], drafts=False, since=date(2026, 1, 3))
    save_import_policy(tmp_path, policy)
    await sync()
    mail.fetch_folder_messages_full.assert_awaited_once_with({2})
    assert mail.reads == [("full", folder, 2)]
    assert list(state.snapshot.index.live_uids[folder]) == [2]
    catalog = (await http.get("folders", params={"archive_first": True, "unread": "deferred"})).json()
    row, = catalog["folders"]
    assert (row["path"], row["unread_count"], row["imap_unread_count"]) == (folder, 1, 2)
    assert calls == []
    async with async_sessionmaker(engine)() as db:
        dirty = replace(state.snapshot.coverage[folder], digest=b"")
        assert await verified_imap_unread_counts(db, {folder: dirty}) == {folder: 2}

    mail.reads.clear()
    mail.fetch_folder_messages_full.reset_mock()
    mail.add("INBOX", 3, "new-parent", 8)
    mail.add(folder, 3, "new-child", 8)
    await sync()
    assert mail.reads == [("flags", folder, 3), ("headers", folder, (3,))]
    mail.fetch_folder_messages_full.assert_awaited_once_with({3})
    assert set(state.snapshot.index.live_uids[folder]) == {2, 3}

    # Expanding the fixed window must re-evaluate the previously ignored UID.
    save_import_policy(tmp_path, ImportPolicy(folders=[folder], drafts=False))
    await sync()
    assert set(state.snapshot.index.live_uids[folder]) == {1, 2, 3}
    save_import_policy(tmp_path, policy)
    await sync()
    assert set(state.snapshot.index.live_uids[folder]) == {1, 2, 3}
    del mail.messages[folder][3]
    await sync()
    assert set(state.snapshot.index.live_uids[folder]) == {1, 2}
    assert len(state.snapshot.index.by_folder[folder]) == 3

    # Replacing the selection or deferring import never removes archived mail.
    mail.reads.clear()
    save_import_policy(tmp_path, ImportPolicy(folders=[], drafts=False))
    await sync()
    assert mail.reads == []
    assert len(state.snapshot.index.by_folder[folder]) == 3
    assert not state.snapshot.index.live_uids
    assert len(list(tmp_path.rglob("*.eml"))) == 3


@pytest.mark.asyncio
async def test_drafts_only_and_suspended_mirroring(panel, tmp_path):
    mail, sync, state, *_ = panel
    mail.add("INBOX", 1, "new", 1)
    mail.add("Filed", 2, "external-draft", 2)
    discover = mail.discover_move_folders

    async def with_drafts():
        enabled, folders = await discover()
        return enabled, [replace(f, kind="drafts") if f.path == "Filed" else f for f in folders]

    mail.discover_move_folders = with_drafts
    save_import_policy(tmp_path, ImportPolicy(folders=[], drafts=True))
    await sync()
    assert mail.reads == [("full", "Filed", 1)]
    assert list(state.snapshot.index.by_folder) == ["Filed"]
    save_import_policy(tmp_path, ImportPolicy(folders=["Filed"], drafts=False))
    mail.add("Filed", 3, "another-draft", 3)
    mail.reads.clear()
    await sync()
    assert mail.reads == []
    sessions = Mock()
    await draft_worker.sync_drafts(sessions, tmp_path)
    sessions.assert_not_called()
    assert not draft_worker.directory(tmp_path).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [True, False])
async def test_idle_only_signals_the_policy_aware_archive_job(tmp_path, monkeypatch, deferred):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    imap = Mock(fetch_new_messages=AsyncMock())
    event = None if deferred else asyncio.Event()
    monitor = EmailMonitor(imap, archive_wakeup=event)
    folders = [] if deferred else ["INBOX"]
    save_import_policy(tmp_path, ImportPolicy(folders=folders, drafts=False, since=date(2026, 1, 3)))
    monitor._on_inbox_change()
    await monitor._check_new_messages()
    imap.fetch_new_messages.assert_not_awaited()
    if event:
        assert event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [True, False])
async def test_selected_archive_is_local_even_before_first_scan(panel, tmp_path, monkeypatch, deferred):
    mail, sync, _, http, calls, _ = panel
    monkeypatch.setattr(settings, "app_setup_key", SecretStr("a" * 64))
    monkeypatch.setattr(settings, "mail_sync_on_start", not deferred)
    mail.add("INBOX", 1, "not-selected", 1)
    mail.add("Filed", 2, "selected", 1)
    save_import_policy(tmp_path, ImportPolicy(folders=[] if deferred else ["Filed"], drafts=False))
    params = {"archive_first": True, "unread": "deferred"}
    archive = (await http.get("folders", params=params)).json()
    assert archive["archive_selection"] == ("deferred" if deferred else "selected")
    assert archive["folders"] == []
    assert not archive["unread_deferred"]
    if deferred:
        assert archive["archive"]["state"] == "disabled"
    else:
        await sync()
        archive = (await http.get("folders", params=params)).json()
        assert [f["path"] for f in archive["folders"]] == ["Filed"]
    for query in ({}, {"important_only": True}):
        response = await http.get("folders/threads", params={"path": "INBOX", "archive_first": True, **query})
        assert response.status_code == 404
    assert calls == []

    @asynccontextmanager
    async def online(**kwargs):
        calls.append("IMAP")
        yield mail

    monkeypatch.setattr(workspace, "imap_session", online)
    live = (await http.get("folders", params={"archive_first": False, "unread": "deferred"})).json()
    assert live["archive_selection"] == archive["archive_selection"]
    assert [f["path"] for f in live["folders"]] == ["INBOX", "Filed", "Empty"]
    assert live["unread_deferred"]
    assert calls == ["IMAP"]
    assert (await http.get("folders", params=params)).json()["folders"] == archive["folders"]
