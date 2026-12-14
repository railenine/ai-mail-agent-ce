import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import workspace
from src.config import settings
from src.db import get_engine, init_db
from src.db.archive_models import EmailMailbox
from src.db.models import Email
from src.mail import thread_counts
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader, group_headers
from src.mail.folders import MailboxFolder
from src.mail.thread_browse import load_thread
from src.mail.thread_counts import ThreadCount, count_live_threads


def header(uid, own, *refs, subject="Conversation", sender="Person <person@example.test>"):
    mid = f"<{own}@test>" if own else None
    identifiers = tuple(f"<{ref}@test>" for ref in refs) + ((mid,) if mid else ())
    return FolderHeader(uid, subject, sender, None, True, mid, identifiers)


class HeaderMailbox:
    def __init__(self, rows):
        self.folders = [
            MailboxFolder(path, "/", True, kind={"INBOX": "inbox", "Sent": "sent", "Trash": "trash"}.get(path, "folder"))
            for path in rows
        ] + [MailboxFolder("NoSelect", "/", False)]
        self.rows = rows
        self.commands = []
        self.failures = {}
        self.search_failures = {}
        self.path = None

    async def examine_folder(self, folder):
        self.path = folder.path
        self.commands.append(("examine", self.path))
        return 7, len(self.rows[self.path])

    async def browse_folder_headers(self, total, offset=0):
        self.commands.append(("headers", self.path, offset))
        if self.path in self.failures:
            await self.failures[self.path]()
        end = total - offset
        return self.rows[self.path][max(0, end - FOLDER_WINDOW):end]

    browse_received_headers = browse_folder_headers

    async def discover_move_folders(self):
        return True, self.folders

    async def browse_folder_messages(self, _):
        pytest.fail("listing must not request message bodies")

    async def find_thread_headers(self, identifiers):
        assert len(identifiers) <= 8
        self.commands.append(("search-id", self.path, identifiers))
        if self.path in self.search_failures:
            await self.search_failures[self.path]()
        rows = [h for h in self.rows[self.path] if set(h.identifiers).intersection(identifiers)]
        return rows[-30:], len(rows) > 30

    async def sender_headers(self, addresses):
        assert len(addresses) <= 8
        self.commands.append(("search-sender", self.path, addresses))
        if self.path in self.search_failures:
            await self.search_failures[self.path]()
        rows = [h for h in self.rows[self.path] if any(a in h.sender.casefold() for a in addresses)]
        return rows[-200:], len(rows) > 200


async def run_count(client, source, *, offset=0):
    folder = next(f for f in client.folders if f.path == source)
    epoch, size = await client.examine_folder(folder)
    headers = await client.browse_folder_headers(size, offset)
    groups = group_headers(headers, by_cargo=folder.by_cargo)
    return await count_live_threads(client, folder, client.folders, epoch, size, headers, offset, groups)


@pytest.mark.asyncio
async def test_twelve_live_rows_get_four_members_without_changing_bound_source(monkeypatch):
    paths = ("INBOX", "Sent", "Projects", "Trash")
    rows = {path: [] for path in paths}
    for uid in range(1, 13):
        subject, root, first = f"Topic {uid}", f"root{uid}", f"first{uid}"
        rows["INBOX"].append(header(uid, first, root, subject=f"Re: {subject}"))
        rows["Sent"].append(header(uid, f"sent{uid}", root, first, subject=f"Re: {subject}"))
        rows["Projects"].append(header(uid, root, subject=subject))
        rows["Trash"].extend([
            header(uid * 2 - 1, f"trash{uid}", first, subject=f"Re: {subject}"),
            header(uid * 2, first, root, subject=f"Re: {subject}"),  # Another copy of the INBOX member.
        ])
    client = HeaderMailbox(rows)

    @asynccontextmanager
    async def session():
        yield client

    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "imap_move_enabled", True)
    monkeypatch.setattr(workspace, "imap_session", session)
    database = AsyncMock()
    database.execute.return_value = []
    listing = await workspace.list_imap_threads(path="INBOX", offset=0, q="", live_only=True, db=database)
    assert isinstance(listing, workspace.BoundFolderThreads) and listing.account_key
    assert (listing.uid_validity, listing.total, listing.scanned, listing.has_more) == (7, 12, 12, False)
    assert [(row.uids, row.subject, row.message_count, row.message_count_partial) for row in listing.threads] == [
        ([uid], f"Re: Topic {uid}", 4, False) for uid in range(12, 0, -1)
    ]
    assert Counter(cmd[1] for cmd in client.commands if cmd[0] == "headers") == dict.fromkeys(paths, 1)
    assert all(cmd[0] in {"headers", "examine"} for cmd in client.commands)

    # Independently open one source row with the existing reader's real discovery
    # algorithm. Off-folder UIDs deliberately overlap the selected INBOX UID.
    reader = HeaderMailbox(rows)

    async def bodies(uids):
        return [{
            "uid": h.uid, "subject": h.subject, "sender": h.sender, "message_id": h.message_id,
            "identifiers": h.identifiers, "received_at": h.received_at, "sent_at": None,
        } for h in rows[reader.path] if h.uid in uids]

    async def find(identifiers):
        return [h for h in rows[reader.path] if set(identifiers).intersection(h.identifiers)], False

    reader.browse_folder_messages = bodies
    reader.find_thread_headers = find
    source = reader.folders[0]
    await reader.examine_folder(source)
    cards, partial = await load_thread(reader, source, reader.folders, {12}, source_validity=7)
    assert not partial and len(cards) == listing.threads[0].message_count
    assert {m["folder"] for m in cards} == set(paths)


@pytest.mark.asyncio
async def test_counts_reader_topic_fallback_but_not_unrelated_reply_or_different_sender():
    inbox = [header(1, "root")]
    sent = [
        header(1, "same-topic", subject="Fwd: CONVERSATION"),
        header(2, "reply", "somewhere-else"),  # Explicit ancestry takes precedence.
        header(3, "other-person", sender="Other <another@example.test>"),
    ]
    assert await run_count(HeaderMailbox({"INBOX": inbox, "Sent": sent}), "INBOX") == [ThreadCount(2)]


@pytest.mark.asyncio
async def test_counts_follow_the_reader_cargo_scope_not_a_global_reply_graph():
    root = header(1, "root", "chain", subject="NOV 69, Груз 123")
    same = header(1, "same", "chain", subject="Груз 123")
    different = header(2, "different", "chain", subject="Груз 456")
    assert await run_count(HeaderMailbox({
        "Перемещения": [root], "Sent": [same, different],
    }), "Перемещения") == [ThreadCount(2)]


@pytest.mark.asyncio
async def test_source_older_page_and_offset_reuse_when_finding_members():
    headers = [header(1, "older", "chain"), *[
        header(uid, f"noise{uid}", subject=f"Unrelated {uid}") for uid in range(2, FOLDER_WINDOW + 1)
    ], header(FOLDER_WINDOW + 1, "newer", "chain")]
    mailbox = HeaderMailbox({"INBOX": headers})
    counts = await run_count(mailbox, "INBOX")
    assert counts[0] == ThreadCount(2)
    assert [cmd[2] for cmd in mailbox.commands if cmd[0] == "headers"] == [0, FOLDER_WINDOW]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ConnectionError, NotImplementedError, "timeout", "size"])
async def test_capped_or_unavailable_folder_never_claims_exact_total(monkeypatch, failure):
    duplicate_seeds = [header(1, "same", "chain"), header(2, "same", "chain")]
    mailbox = HeaderMailbox({
        "INBOX": duplicate_seeds,
        "Sent": [header(1, "sent", "chain")],
        "Unverified": [header(1, "missing", "chain")],
    })

    async def fail():
        if failure == "timeout":
            await asyncio.sleep(1)
        else:
            raise failure

    if failure == "timeout":
        monkeypatch.setattr(thread_counts, "COUNT_TIMEOUT", 0.01)
    if failure == "size":
        monkeypatch.setattr(thread_counts, "MAX_HEADERS", 3)
        monkeypatch.setattr(thread_counts, "MAX_SEARCHES", 0)
    else:
        mailbox.failures["Unverified"] = fail
        mailbox.search_failures["Unverified"] = fail
    assert await run_count(mailbox, "INBOX") == [ThreadCount(2, partial=True)]
    if failure == "size":
        assert ("headers", "Unverified", 0) not in mailbox.commands


@pytest.mark.asyncio
async def test_unverifiable_source_keeps_deduplicated_local_members(monkeypatch):
    inbox = [header(1, "same", "chain"), header(2, "same", "chain"), header(3, "other", "chain")]
    mailbox = HeaderMailbox({"INBOX": inbox, "Sent": [header(1, "sent", "chain")]})
    monkeypatch.setattr(thread_counts, "MAX_HEADERS", 2)
    monkeypatch.setattr(thread_counts, "MAX_SEARCHES", 0)
    assert await run_count(mailbox, "INBOX") == [ThreadCount(2, partial=True)]
    assert mailbox.commands == [("examine", "INBOX"), ("headers", "INBOX", 0), ("examine", "Sent")]


def filler(start, stop):
    return [header(i, None, subject=f"Noise {i}", sender="") for i in range(start, stop)]


@pytest.mark.asyncio
async def test_large_folders_search_batched_references_and_topics_beyond_visible_page():
    inbox = [
        header(1, "root", subject="Window"),
        *filler(2, 280),
        header(280, "new", "root", subject="Re: Window"),
        header(281, "topic", subject="Different topic"),
    ]
    sent = [
        header(1, "sent", "root", subject="Re: Window"),
        header(2, "topic-copy", subject="Fwd: DIFFERENT topic"),
        *filler(3, 282),
    ]
    mailbox = HeaderMailbox({"INBOX": inbox, "Sent": sent})
    counts = await run_count(mailbox, "INBOX")
    assert counts[:2] == [ThreadCount(2), ThreadCount(3)]
    assert all(count == ThreadCount(1) for count in counts[2:])
    assert [cmd for cmd in mailbox.commands if cmd[0] == "headers"] == [("headers", "INBOX", 0)]
    for path in ("INBOX", "Sent"):
        first = next(cmd[2] for cmd in mailbox.commands if cmd[:2] == ("search-id", path))
        assert {"<root@test>", "<new@test>", "<topic@test>"}.issubset(first)
        assert sum(cmd[:2] == ("search-sender", path) for cmd in mailbox.commands) == 1


@pytest.mark.asyncio
async def test_large_source_does_not_hide_members_found_in_small_sent():
    inbox = [header(1, "root"), *filler(2, 280), header(280, "new", "root")]
    mailbox = HeaderMailbox({"INBOX": inbox, "Sent": [header(1, "sent", "root")]})
    assert (await run_count(mailbox, "INBOX"))[0] == ThreadCount(3)
    assert ("headers", "Sent", 0) in mailbox.commands


@pytest.mark.asyncio
async def test_large_source_search_failure_keeps_verified_sent_members():
    inbox = [header(1, "root"), *filler(2, 280), header(280, "new", "root")]
    mailbox = HeaderMailbox({"INBOX": inbox, "Sent": [header(1, "sent", "root")]})

    async def unavailable():
        raise ConnectionError

    mailbox.search_failures["INBOX"] = unavailable
    assert (await run_count(mailbox, "INBOX"))[0] == ThreadCount(2, partial=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("large_sent", [False, True], ids=["shared-snapshot", "targeted"])
async def test_id_discovered_in_later_mailbox_does_not_claim_exact_reader_count(large_sent):
    sent = [header(1, "late", "bridge", subject="Re: Window")]
    projects = [header(1, "bridge", "root", subject="Re: Window")]
    if large_sent:
        sent.extend(filler(2, 280))
        projects.extend(filler(2, 280))
    mailbox = HeaderMailbox({"INBOX": [header(1, "root", subject="Window")], "Sent": sent, "Projects": projects})
    # The reader inspects Sent before Projects and does not revisit it. The
    # badge must not imply that the two reader cards are the complete thread.
    assert await run_count(mailbox, "INBOX") == [ThreadCount(2, partial=True)]
    if large_sent:
        sent_queries = [cmd[2] for cmd in mailbox.commands if cmd[:2] == ("search-id", "Sent")]
        assert sent_queries == [("<root@test>",), ("<bridge@test>",)]


@pytest.mark.asyncio
async def test_targeted_search_budget_is_global_and_retains_verified_small_folder(monkeypatch):
    inbox = [header(1, "root"), *filler(2, 280), header(280, "new", "root")]
    remote = [header(1, "remote", "root"), *filler(2, 280)]
    mailbox = HeaderMailbox({"INBOX": inbox, "Sent": [header(1, "sent", "root")], "Projects": remote})
    monkeypatch.setattr(thread_counts, "MAX_SEARCHES", 1)
    assert (await run_count(mailbox, "INBOX"))[0] == ThreadCount(3, partial=True)
    assert sum(cmd[0].startswith("search") for cmd in mailbox.commands) == 1


@pytest.mark.asyncio
async def test_reader_search_cap_marks_even_a_complete_header_snapshot_partial():
    mailbox = HeaderMailbox({
        "INBOX": [header(1, "root")],
        "Sent": [header(uid, f"reply{uid}", "root") for uid in range(1, 32)],
    })
    assert await run_count(mailbox, "INBOX") == [ThreadCount(31, partial=True)]


@pytest.mark.asyncio
async def test_changed_folder_epoch_discards_optional_headers():
    mailbox = HeaderMailbox({
        "INBOX": [header(1, "root")],
        "Sent": [header(1, "reply", "root")],
    })
    examine = mailbox.examine_folder

    async def drift(folder):
        _, size = await examine(folder)
        return (8 if ("headers", folder.path, 0) in mailbox.commands and folder.path == "Sent" else 7), size

    mailbox.examine_folder = drift
    assert await run_count(mailbox, "INBOX") == [ThreadCount(1, partial=True)]


@pytest.mark.asyncio
async def test_archived_count_matches_reader_and_deduplicates_mailbox_aliases(monkeypatch):
    monkeypatch.setattr(settings, "imap_enabled", True)
    monkeypatch.setattr(settings, "mail_sync_on_start", True)
    monkeypatch.setattr(workspace, "imap_session", Mock(side_effect=AssertionError("archive used IMAP")))
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            now = datetime.now(UTC)
            for uid, paths in enumerate([["INBOX", "Copy"], ["Sent"], ["Projects"]], start=1):
                email = Email(message_id=f"<{uid}@test>", subject=f"Member {uid}", sender="Person",
                              imap_identifiers=["<root@test>", f"<{uid}@test>"])
                for path in paths:
                    db.add(EmailMailbox(email=email, folder=path, uid=uid, uid_validity=7,
                                        is_read=True, last_seen_at=now))
            await db.commit()
            listing = await workspace.list_imap_threads(path="INBOX", offset=0, q="", db=db)
            assert listing.archived and len(listing.threads) == 1
            [row] = listing.threads
            assert row.uids == [1] and not row.message_count_partial
            reader = await workspace.read_imap_messages(path="INBOX", uid_validity=7, uids="1", db=db)
            assert row.message_count == len(reader["messages"]) == 3
    finally:
        await engine.dispose()
