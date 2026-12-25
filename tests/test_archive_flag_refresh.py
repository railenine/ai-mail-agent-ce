"""A flag-only archive pass keeps grouping, never stale per-copy state."""
from datetime import datetime, UTC

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_engine, init_db
from src.mail import archive_workspace as archive
from src.mail.folders import MailboxFolder

pytestmark = pytest.mark.asyncio
INBOX, FILED = (MailboxFolder(path, "/", True) for path in ("INBOX", "Перемещения"))


@pytest_asyncio.fixture
async def mailbox(tmp_path):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            state = archive.WorkspaceArchive()
            identity = archive.account(db, tmp_path)
            for i in range(1, 4):
                db.add(Email(id=i, message_id=f"<{i}@example.test>", subject=f"Subject {i}",
                             sender="sender@example.test", imap_identifiers=["<1@example.test>"] if i == 2 else []))
            await db.flush()
            copies = [EmailMailbox(email_id=mid, folder=path, uid=uid, uid_validity=8, last_seen_at=datetime.now(UTC))
                      for mid, path, uid in [(1, "INBOX", 10), (2, FILED.path, 20), (3, "INBOX", 30)]]
            db.add_all(copies)
            await db.commit()

            async def publish(**kwargs):
                await db.commit()
                coverage = {f.path: archive.FolderCoverage.from_unread_flags(
                    8, [(r.uid, not r.is_read) for r in copies if r.folder == f.path]
                ) for f in (INBOX, FILED)}
                return await state.publish(db, identity, state.generation, [INBOX, FILED], False, coverage, **kwargs)

            assert await publish()
            yield state, db, copies, publish
    finally:
        await engine.dispose()


async def test_flag_only_reuses_groups_and_matches_full_rebuild(mailbox, monkeypatch):
    state, db, copies, publish = mailbox
    before = state.snapshot.index
    assert before.groups[False][1] == (1, 2)
    for seen in [True, False]:
        copies[0].is_read = seen
        with monkeypatch.context() as patch:
            patch.setattr(archive, "group_headers", lambda *a, **k: pytest.fail("unnecessary regrouping"))
            assert await publish()
        after = state.snapshot.index
        assert after.groups is before.groups
        assert after.revision(FILED, 2) != before.revision(FILED, 2)
        assert after.revision(INBOX, 3) == before.revision(INBOX, 3)
        assert after.live_uids["INBOX"][10].is_read is seen
        assert before.live_uids["INBOX"][10].is_read is not seen
        expected = await archive.load_index(db, [INBOX, FILED], state.snapshot.coverage, {},
                                            state.snapshot.identity[-1], before.salt)
        for attr in ("unread", "locations", "title_headers", "anchors", "groups", "revisions", "partial"):
            assert getattr(after, attr) == getattr(expected, attr)
        before = after


async def test_local_pending_read_and_server_confirmation(mailbox):
    state, db, copies, publish = mailbox
    previous = state.snapshot.index
    db.add(ArchivedFolderMembership(email_id=1, folder="INBOX", is_read=True, last_live_epoch=8))
    state.read_changed(1, {"INBOX"}, pending={("INBOX", 10)})
    assert await publish()
    assert state.snapshot.index.groups is previous.groups
    assert state.snapshot.index.by_folder["INBOX"][1].read_sync_pending
    copies[0].is_read = True
    assert await publish()
    index = state.snapshot.index
    assert index.groups is previous.groups
    assert not index.live_uids["INBOX"][10].read_sync_pending
    assert index.by_folder["INBOX"][1].is_read and index.unread["INBOX"] == 1


@pytest.mark.parametrize("reason", ["membership", "uid", "metadata", "sent", "pending", "reported", "epoch"])
async def test_structural_changes_require_fresh_groups(mailbox, monkeypatch, reason):
    state, db, copies, publish = mailbox
    old = state.snapshot.index
    copies[0].is_read = True
    if reason == "uid":
        copies[0].uid = 11
    elif reason == "metadata":
        (await db.get(Email, 3)).subject = "Updated"
    elif reason == "sent":
        async def links(*args):
            return [(1, 3)]
        monkeypatch.setattr(archive, "confirmed_sent_links", links)
    elif reason == "pending":
        state.pending_coverage.add("INBOX")
    elif reason == "epoch":
        state.snapshot.coverage["INBOX"] = archive.FolderCoverage.from_unread_flags(7, [(10, True), (30, True)])
    reported = {1: ("<corrected@example.test>", None)} if reason == "reported" else {}
    assert await publish(membership_changed=reason == "membership", reported=reported)
    assert state.snapshot.index.groups is not old.groups


async def test_write_during_refresh_discards_candidate(mailbox, monkeypatch):
    state, _, copies, publish = mailbox
    before = state.snapshot
    copies[0].is_read = True
    load = archive.load_index

    async def intervening_write(*args, **kwargs):
        candidate = await load(*args, **kwargs)
        state.read_changed(3, {"INBOX"})
        return candidate

    monkeypatch.setattr(archive, "load_index", intervening_write)
    assert not await publish()
    assert state.snapshot is before
    assert not before.index.by_folder["INBOX"][1].is_read
    assert before.index.by_folder["INBOX"][3].is_read
