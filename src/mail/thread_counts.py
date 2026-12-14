"""Best-effort live row counts from bounded, page-wide IMAP header evidence."""

import asyncio
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from aioimaplib import AioImapException

from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader, cargo_scope, nov_scope, topic_key
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient
from src.mail.thread_browse import THREAD_FOLDER_LIMIT, THREAD_SEARCH_PASSES, load_thread, thread_folders

MAX_HEADERS = 250  # Including the original list page; batches are FOLDER_WINDOW each.
COUNT_TIMEOUT = 3
MAX_SEARCHES = 48
MAX_SEARCH_HEADERS = 600
SEARCH_ROUNDS = 3
_BATCH_LIMITS = {"id": 8, "sender": 8, "movement": 12}
_RESULT_LIMITS = {"id": 30, "sender": 200, "movement": 200}
_PROBE_PATTERNS = {
    "id": re.compile(r"<[^\s<>\x00-\x1f\x7f]{1,240}>"),
    "sender": re.compile(r"[\x21-\x7e]{1,254}"),
    "movement": re.compile(r"[0-9./-]{1,40}"),
}
_UNAVAILABLE = (OSError, AioImapException, ValueError, LookupError, RecursionError, NotImplementedError)
Probe = tuple[str, str]


@dataclass(frozen=True)
class ThreadCount:
    total: int
    partial: bool = False


@dataclass
class _Mailbox:
    folder: MailboxFolder
    seeds: list[FolderHeader] = field(default_factory=list)
    state: tuple[int, int] | None = None
    rows: list[FolderHeader] = field(default_factory=list)
    covered: set[Probe] = field(default_factory=set)
    attempted: set[Probe] = field(default_factory=set)
    complete: bool = False
    unstable: bool = False

    def invalidate(self):
        self.rows = self.seeds
        self.covered.clear()
        self.unstable = True


@dataclass
class _Budget:
    searches: int
    headers: int


def _supported(probe: Probe) -> bool:
    kind, term = probe
    return term.isascii() and _PROBE_PATTERNS[kind].fullmatch(term) is not None


def _may_extend(folder: MailboxFolder, group: list[FolderHeader]) -> bool:
    if any(header.identifiers for header in group):
        return True
    if folder.by_cargo:
        return any(cargo_scope(h.subject) or nov_scope(h.subject) for h in group)
    return any(topic_key(h.subject, h.sender, h.message_id, h.identifiers) for h in group)


def _seed_count(group: list[FolderHeader]) -> int:
    return len({("id", h.message_id) if h.message_id else ("uid", h.uid) for h in group})


class _HeaderReader:
    """Replay reader discovery without IMAP operations or MIME/body parsing.

    The header SEARCH candidate caps mirror IMAPClient. The reader still
    verifies exact identifiers, applies its topic/cargo rules and deduplicates.
    """

    def __init__(self, path: str, headers: dict[str, list[FolderHeader]]):
        self._path = path
        self._headers = headers
        self._passes = 0
        self.depth_limited = False

    @property
    def _selected(self) -> list[FolderHeader]:
        return self._headers.get(self._path, [])

    async def examine_folder(self, folder: MailboxFolder) -> tuple[int, int]:
        self._path = folder.path
        self._passes = 0
        # Counts don't need location identity; EXAMINE was already done when collecting.
        return 0, len(self._selected)

    async def browse_folder_messages(self, uids: set[int]) -> list[dict]:
        self.depth_limited |= self._passes >= THREAD_SEARCH_PASSES
        return [{
            "uid": h.uid, "subject": h.subject, "sender": h.sender, "message_id": h.message_id,
            "identifiers": h.identifiers, "received_at": h.received_at, "sent_at": None,
        } for h in self._selected if h.uid in uids]

    async def find_thread_headers(self, identifiers: tuple[str, ...]) -> tuple[list[FolderHeader], bool]:
        self._passes += 1
        valid = [ref for ref in identifiers if _supported(("id", ref))]
        folded = {ref.lower() for ref in valid}
        found = [h for h in self._selected if any(ref.lower() in folded for ref in h.identifiers)]
        return found[-30:], len(valid) < len(identifiers) or len(found) > 30

    async def sender_headers(self, addresses: Iterable[str]) -> tuple[list[FolderHeader], bool]:
        terms = sorted(set(addresses))
        valid = [addr for addr in terms[:8] if _supported(("sender", addr))]
        found = [h for h in self._selected if any(addr in h.sender.casefold() for addr in valid)]
        return found[-200:], len(valid) < len(terms) or len(found) > 200

    async def movement_headers(self, terms: Iterable[str]) -> tuple[list[FolderHeader], bool]:
        terms = sorted(set(terms))
        valid = [term for term in terms[:12] if _supported(("movement", term))]
        found = [h for h in self._selected if any(term in h.subject for term in valid)]
        return found[-200:], len(valid) < len(terms) or len(found) > 200


async def _complete_headers(
    client: IMAPClient, total: int, seen: list[FolderHeader], offset: int | None,
) -> list[FolderHeader] | None:
    by_uid = {header.uid: header for header in seen}
    if len(by_uid) != len(seen):
        return None
    # The caller fetched the page first; when it isn't aligned, refetch the
    # aligned windows and match the visible seed metadata against them.
    reuse = offset is not None and offset % FOLDER_WINDOW == 0
    if not reuse:
        by_uid.clear()
    for start in range(0, total, FOLDER_WINDOW):
        if reuse and start == offset:
            batch = seen
        else:
            batch = await client.browse_folder_headers(total, start)
            for header in batch:
                if header.uid in by_uid:
                    return None
                by_uid[header.uid] = header
        if len(batch) != min(total - start, FOLDER_WINDOW):
            return None
    if len(by_uid) != total or any(h.uid not in by_uid or _thread_fields(by_uid[h.uid]) != _thread_fields(h)
                                  for h in seen):
        return None
    return sorted(by_uid.values(), key=lambda header: header.uid)


def _thread_fields(header: FolderHeader) -> tuple:
    return header.subject, header.sender, header.message_id, header.identifiers


def _movement_probes(group: list[FolderHeader], source: _Mailbox) -> set[str]:
    cargo = {cargo_scope(h.subject) for h in group} - {()}
    novs = {nov_scope(h.subject) for h in group} - {""}
    terms = novs | {term for values in cargo for term in values}
    # Only one alias expansion, like the reader. Do not walk other shipments.
    for h in source.rows:
        found_cargo, found_nov = cargo_scope(h.subject), nov_scope(h.subject)
        if found_cargo in cargo and found_nov:
            terms.add(found_nov)
        if found_nov in novs:
            terms.update(found_cargo)
    return terms


def _probes(group: list[FolderHeader], messages: list[dict], source: _Mailbox) -> list[Probe]:
    probes: list[Probe] = [("id", ref) for h in group for ref in h.identifiers]
    if source.folder.by_cargo:
        probes.extend(("movement", term) for term in sorted(_movement_probes(group, source)))
    else:
        for h in group:
            topic = topic_key(h.subject, h.sender, h.message_id, h.identifiers)
            if topic:
                probes.append(("sender", topic[1]))
    probes.extend(("id", ref) for message in messages for ref in message["identifiers"])
    return list(dict.fromkeys(probes))


def _needed(probe: Probe, mailbox: _Mailbox, source: _Mailbox) -> bool:
    return probe[0] != "movement" or mailbox is source


async def _targeted(
    client: IMAPClient, mailbox: _Mailbox, probes: list[Probe], source: _Mailbox, budget: _Budget,
) -> None:
    if mailbox.complete or mailbox.unstable or mailbox.state is None:
        return
    batches = {}
    for kind, size in _BATCH_LIMITS.items():
        if budget.headers < _RESULT_LIMITS[kind]:
            continue
        terms = [p for p in probes if p[0] == kind and p not in mailbox.attempted
                 and _needed(p, mailbox, source) and _supported(p)]
        batches[kind] = [terms[i:i + size] for i in range(0, len(terms), size)]
    if not any(batches.values()) or not budget.searches:
        return
    try:
        if await client.examine_folder(mailbox.folder) != mailbox.state:
            mailbox.invalidate()
            return
        methods = {"id": "find_thread_headers", "sender": "sender_headers", "movement": "movement_headers"}
        by_uid = {h.uid: h for h in mailbox.rows}
        covered = set()
        # Interleave probe kinds, and do not let one big folder exhaust the
        # budget before any later folder has been searched.
        allowance = min(budget.searches, max(6, MAX_SEARCHES // 2))
        for index in range(max(map(len, batches.values()))):
            for kind, chunks in batches.items():
                if not allowance:
                    break
                if index >= len(chunks) or budget.headers < _RESULT_LIMITS[kind]:
                    continue
                batch = chunks[index]
                mailbox.attempted.update(batch)
                budget.searches -= 1
                allowance -= 1
                try:
                    lookup = getattr(client, methods[kind], None)
                    if lookup is None:
                        continue
                    rows, limited = await lookup(tuple(term for _, term in batch))
                except TimeoutError:
                    raise
                except _UNAVAILABLE:
                    continue
                budget.headers -= len(rows)
                for h in rows:
                    previous = by_uid.get(h.uid)
                    if previous is not None and _thread_fields(previous) != _thread_fields(h):
                        mailbox.invalidate()
                        return
                    by_uid[h.uid] = h
                if not limited:
                    covered.update(batch)
            if not allowance:
                break
        if await client.examine_folder(mailbox.folder) != mailbox.state:
            mailbox.invalidate()
            return
        mailbox.rows = sorted(by_uid.values(), key=lambda h: h.uid)
        mailbox.covered.update(covered)
    except TimeoutError:
        raise
    except _UNAVAILABLE:
        return


def _missed_link(source: _Mailbox, mailboxes: list[_Mailbox], messages: list[dict], group: list[FolderHeader]) -> bool:
    """A later folder can reveal an ID after the reader has left an early folder."""
    references = {ref for m in messages for ref in m["identifiers"]}
    slots = {(m["folder"], m["uid"]) for m in messages}
    known_ids = {m["message_id"] for m in messages} - {None, ""}
    by_cargo = source.folder.by_cargo
    local_subjects = [m["subject"] for m in messages if m["folder"] == source.folder.path]
    scopes = {cargo_scope(s) for s in local_subjects} if by_cargo else set()
    novs = {nov_scope(s) for s in local_subjects} - {""} if by_cargo else set()
    business = by_cargo and any(cargo_scope(h.subject) or nov_scope(h.subject) for h in group)
    return any(
        references.intersection(h.identifiers)
        and (mailbox.folder.path, h.uid) not in slots
        and h.message_id not in known_ids
        and (not by_cargo or cargo_scope(h.subject) in scopes)
        and (not business or cargo_scope(h.subject) or nov_scope(h.subject) in novs)
        for mailbox in mailboxes if not (business and mailbox is source)
        for h in mailbox.rows
    )


async def _replay(
    folder: MailboxFolder, folders: list[MailboxFolder], mailboxes: list[_Mailbox],
    groups: list[list[FolderHeader]], seeds: list[ThreadCount],
) -> list[tuple[list[dict], bool, list[Probe]]]:
    snapshot = {m.folder.path: m.rows for m in mailboxes}
    results = []
    for group, seed in zip(groups, seeds, strict=True):
        if not seed.partial:
            results.append(([], False, []))
            continue
        reader = _HeaderReader(folder.path, snapshot)
        try:
            messages, partial = await load_thread(reader, folder, folders, {h.uid for h in group})
            probes = _probes(group, messages, mailboxes[0])
        except _UNAVAILABLE:
            results.append(([], True, []))
        else:
            results.append((messages, partial or reader.depth_limited or len(messages) >= FOLDER_WINDOW, probes))
    return results


def seed_thread_counts(folder: MailboxFolder, groups: list[list[FolderHeader]]) -> list[ThreadCount]:
    """Derive counts from verified page groups alone, without reading any more IMAP data."""
    counts = []
    for group in groups:
        total = _seed_count(group)
        try:
            partial = _may_extend(folder, group)
        except _UNAVAILABLE:
            partial = True
        counts.append(ThreadCount(total, partial))
    return counts


async def count_live_threads(
    client: IMAPClient, folder: MailboxFolder, folders: list[MailboxFolder], validity: int,
    total: int, headers: list[FolderHeader], offset: int | None, groups: list[list[FolderHeader]],
    *, complete_source: list[FolderHeader] | None = None, source_other_uids: tuple[int, ...] | None = None,
    discarded_headers: int = 0,
) -> list[ThreadCount]:
    counts = seed_thread_counts(folder, groups)
    if not any(count.partial for count in counts):
        return counts

    candidates = thread_folders(folder, folders)
    paths = Counter(item.path for item in candidates)
    mailboxes = [_Mailbox(candidate, unstable=paths[candidate.path] != 1)
                 for candidate in candidates[:THREAD_FOLDER_LIMIT]]
    source = mailboxes[0]
    source.seeds = source.rows = headers
    remaining = MAX_HEADERS - discarded_headers - len(complete_source if complete_source is not None else headers)
    budget = _Budget(MAX_SEARCHES, MAX_SEARCH_HEADERS)
    try:
        async with asyncio.timeout(COUNT_TIMEOUT):
            for mailbox in mailboxes:
                if mailbox.unstable:
                    continue
                try:
                    mailbox.state = (validity, total) if mailbox is source else await client.examine_folder(mailbox.folder)
                    _, size = mailbox.state
                    if mailbox is source and complete_source is not None:
                        # The receipt scan already verified the complete set.
                        rows = sorted(complete_source, key=lambda h: h.uid)
                    elif mailbox is source and source_other_uids is not None:
                        needed = len(source_other_uids)
                        if needed > remaining or needed + len(headers) != size:
                            continue
                        remaining -= needed
                        rows = list(headers)
                        for start in range(0, needed, FOLDER_WINDOW):
                            rows.extend(await client.browse_folder_uid_headers(
                                list(source_other_uids[start:start + FOLDER_WINDOW]),
                            ))
                        rows.sort(key=lambda h: h.uid)
                    else:
                        aligned = offset is not None and offset % FOLDER_WINDOW == 0
                        reused = len(headers) if mailbox is source and aligned else 0
                        needed = size - reused
                        if needed > remaining or needed < 0:
                            continue
                        remaining -= needed
                        rows = await _complete_headers(client, size, mailbox.seeds, offset if mailbox is source else None)
                    if rows is None:
                        continue
                    if size and await client.examine_folder(mailbox.folder) != mailbox.state:
                        mailbox.invalidate()
                        continue
                    mailbox.rows, mailbox.complete = rows, True
                except TimeoutError:
                    raise
                except _UNAVAILABLE:
                    continue

            for _ in range(SEARCH_ROUNDS):
                if all(m.complete or m.unstable for m in mailboxes) or not budget.searches:
                    break
                replays = await _replay(folder, folders, mailboxes, groups, counts)
                probes = list(dict.fromkeys(p for _, _, probes in replays for p in probes))
                before = budget.searches
                for mailbox in mailboxes:
                    await _targeted(client, mailbox, probes, source, budget)
                if budget.searches == before:
                    break
    except TimeoutError:
        pass  # Keep all folder evidence verified before the timeout.

    replays = await _replay(folder, folders, mailboxes, groups, counts)
    result = []
    for group, seed, (messages, partial, probes) in zip(groups, counts, replays, strict=True):
        if not seed.partial or not messages or source.unstable:
            result.append(seed)
            continue
        if not source.complete and any(p[0] == "movement" and p not in source.covered for p in probes):
            # A missing source subject can change whether a NOV alias resolves
            # unambiguously. Do not use cross-folder counts for that scope.
            result.append(seed)
            continue
        partial |= len(candidates) > THREAD_FOLDER_LIMIT or any(
            not m.complete and (m.unstable or any(_needed(p, m, source) and p not in m.covered for p in probes))
            for m in mailboxes
        ) or _missed_link(source, mailboxes, messages, group)
        result.append(ThreadCount(max(seed.total, len(messages)) if partial else len(messages), partial))
    return result
