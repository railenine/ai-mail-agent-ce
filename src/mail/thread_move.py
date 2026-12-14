"""Read-only checklist planning and preflight for exact live mailbox identities."""

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from aioimaplib import AioImapException

from src.mail.folder_browse import FolderHeader, cargo_scope, nov_scope, topic_key
from src.mail.folders import MailboxFolder, move_source_state
from src.mail.imap_client import IMAPClient, MOVE_ID_BATCH, searchable_move_id
from src.mail.imap_move import (
    IMAPMoveError,
    listed_mailbox,
    listed_target,
    mailbox_wire_key,
    move_folder_listing,
    valid_uid,
)

MAX_FOLDERS = 24
MAX_HEADERS = 500
MAX_ROWS = 50
MAX_TARGET_SEARCHES = 48
MAX_TARGET_ROUNDS = 4
TIME_LIMIT = 10
SPARSE_TIME_LIMIT = 3
_REMOTE_ERRORS = (OSError, AioImapException, ValueError)


@dataclass
class _Snapshot:
    folder: MailboxFolder
    validity: int
    uids: set[int]
    headers: list[FolderHeader] = field(default_factory=list)


@dataclass
class _SparseMailbox:
    folder: MailboxFolder
    identity: tuple[int, int]
    attempted: set[str] = field(default_factory=set)
    unstable: bool = False


def _folder_signature(folder: MailboxFolder) -> tuple:
    # MailboxFolder's display-oriented equality deliberately ignores these fields.
    return (
        folder.path, folder.wire_name, folder.delimiter, folder.selectable,
        move_source_state(folder), frozenset(flag.lower() for flag in folder.flags),
    )


async def _listing(client: IMAPClient) -> list[MailboxFolder]:
    return move_folder_listing(await client.move_folder_listing())


async def _read_move_anchor(
    client: IMAPClient, source: MailboxFolder, validity: int, uid: int,
) -> FolderHeader:
    uids = {uid}
    epoch, _ = await client.examine_move_folder(source)
    if epoch != validity or await client.search_move_uids(uids) != uids:
        raise IMAPMoveError("stale_source")
    [anchor] = await client.fetch_move_headers(uids)
    epoch, _ = await client.examine_move_folder(source)
    if epoch != validity or await client.search_move_uids(uids) != uids:
        raise IMAPMoveError("stale_source")
    return anchor


async def _retain_confirmed_anchor(
    client: IMAPClient,
    located: dict[tuple[str, int], tuple[MailboxFolder, int, FolderHeader]],
    slot: tuple[str, int], validity: int,
) -> None:
    """On drift, keep the independently read anchor only if its UID still exists."""
    record = located.pop(slot, None)
    if record is None or record[1] != validity:
        return
    uid = {slot[1]}
    try:
        if await client.search_move_uids(uid) == uid:
            located[slot] = record
    except TimeoutError:
        raise
    except (IMAPMoveError, *_REMOTE_ERRORS):
        pass


def _preview_row(
    folder: MailboxFolder, validity: int, header: FolderHeader, target_key: bytes,
) -> dict:
    state = "already_at_destination" if mailbox_wire_key(folder) == target_key else move_source_state(folder)
    return {
        "folder": folder.path, "uid_validity": validity, "uid": header.uid,
        "subject": header.subject, "sender": header.sender, "date": header.received_at.isoformat(),
        "state": state,
    }


async def preview_message_move(
    client: IMAPClient, *, anchor_folder: str, anchor_uidvalidity: int, anchor_uid: int,
    destination_folder: str,
) -> dict:
    """Preview one exact IMAP location; never search for other thread members."""
    if not valid_uid(anchor_uidvalidity) or not valid_uid(anchor_uid):
        raise IMAPMoveError("invalid_source_identity")
    try:
        async with asyncio.timeout(TIME_LIMIT):
            folders = await _listing(client)
            source = listed_mailbox(folders, anchor_folder)
            target = listed_target(folders, destination_folder)
            destination_epoch, _ = await client.examine_move_folder(target, error="stale_destination")
            anchor = await _read_move_anchor(client, source, anchor_uidvalidity, anchor_uid)
    except _REMOTE_ERRORS as exc:
        raise IMAPMoveError("imap_unavailable") from exc
    return {
        "destination_uidvalidity": destination_epoch, "complete": True,
        "rows": [_preview_row(source, anchor_uidvalidity, anchor, mailbox_wire_key(target))],
    }


def _exact_closure(anchor: tuple[str, int], headers: dict[tuple[str, int], FolderHeader]) -> set[tuple[str, int]]:
    if anchor not in headers:
        return set()
    by_identifier = defaultdict(list)
    for slot, header in headers.items():
        for identifier in header.identifiers:
            by_identifier[identifier].append(slot)
    slots, pending, identifiers = {anchor}, [anchor], set()
    while pending:
        for identifier in headers[pending.pop()].identifiers:
            if identifier in identifiers:
                continue
            identifiers.add(identifier)
            for slot in by_identifier[identifier]:
                if slot not in slots:
                    slots.add(slot)
                    pending.append(slot)
    return slots


def _heuristics_may_differ(
    anchor: MailboxFolder, exact: set[tuple[str, int]], headers: dict[tuple[str, int], FolderHeader],
) -> bool:
    # Live rows can group by same sender/topic even with different reply chains.
    # Do not offer bulk selection when weaker UI heuristics could add members.
    def topic(header: FolderHeader):
        return topic_key(header.subject, header.sender, header.message_id, (header.message_id,))

    try:
        exact_topics = {topic(headers[slot]) for slot in exact} - {None}
        if exact_topics and any(slot not in exact and topic(header) in exact_topics for slot, header in headers.items()):
            return True
    except (RecursionError, ValueError):
        return True  # An untrusted From header prevented comparing UI grouping.
    # «Перемещения» groups by shipment/NOV aliases; the set of aliases can
    # depend on the window from which the row was opened. Do not claim exact
    # reply-chain completeness for those business-rule groups.
    return anchor.by_cargo and any(
        cargo_scope(headers[slot].subject) or nov_scope(headers[slot].subject) for slot in exact
    )


async def _discover_sparse_members(
    client: IMAPClient, mailboxes: list[_SparseMailbox], anchor: tuple[str, int],
    located: dict[tuple[str, int], tuple[MailboxFolder, int, FolderHeader]],
    *, headers_left: int, target_key: bytes, destination_epoch: int,
) -> None:
    """Recover individually selectable rows, never claim a complete census."""
    searches_left = MAX_TARGET_SEARCHES
    for _ in range(MAX_TARGET_ROUNDS):
        if anchor not in located or not headers_left or not searches_left:
            return
        headers = {slot: record[2] for slot, record in located.items()}
        exact = _exact_closure(anchor, headers)
        terms = sorted({ref for slot in exact for ref in headers[slot].identifiers if searchable_move_id(ref)})
        before = searches_left
        for mailbox in mailboxes:
            if not searches_left or not headers_left or anchor not in located:
                return
            probes = [ref for ref in terms if ref not in mailbox.attempted]
            if mailbox.unstable or not probes:
                continue
            folder = mailbox.folder
            path = folder.path
            existing = {slot[1] for slot in located if slot[0] == path}
            batch = tuple(probes[:MOVE_ID_BATCH])
            batch_ids = set(batch)
            mailbox.attempted.update(batch_ids)
            searches_left -= 1
            try:
                identity = await client.examine_move_folder(folder)
                if mailbox_wire_key(folder) == target_key and identity[0] != destination_epoch:
                    raise IMAPMoveError("stale_destination")
                if identity != mailbox.identity:
                    mailbox.unstable = True
                    continue
                candidates = await client.search_move_thread_candidates(batch)
                to_fetch = candidates - existing
                if len(to_fetch) > headers_left:
                    continue
                headers_left -= len(to_fetch)
                fetched = await client.fetch_move_headers(to_fetch) if to_fetch else []
                if len(fetched) != len(to_fetch) or {h.uid for h in fetched} != to_fetch:
                    raise IMAPMoveError("stale_source")
                identity = await client.examine_move_folder(folder)
                if mailbox_wire_key(folder) == target_key and identity[0] != destination_epoch:
                    raise IMAPMoveError("stale_destination")
                observed = existing | candidates
                if identity != mailbox.identity or (observed and await client.search_move_uids(observed) != observed):
                    mailbox.unstable = True
                    continue
                for header in fetched:
                    if batch_ids.intersection(header.identifiers):
                        located[(path, header.uid)] = (folder, identity[0], header)
            except TimeoutError:
                raise
            except IMAPMoveError as exc:
                if exc.code == "stale_destination":
                    raise
            except _REMOTE_ERRORS:
                pass
            finally:
                if mailbox.unstable:
                    for uid in existing:
                        if (path, uid) != anchor:
                            located.pop((path, uid), None)
                    if path == anchor[0]:
                        await _retain_confirmed_anchor(client, located, anchor, identity[0])
        if searches_left == before:
            return


async def preview_thread_move(
    client: IMAPClient, *, anchor_folder: str, anchor_uidvalidity: int, anchor_uid: int,
    destination_folder: str,
) -> dict:
    """Resolve exact live header links; never SELECT writable or fetch a body.

    IMAPMoveError means no valid preview (e.g. invalid/stale anchor, invalid
    or unverified destination, unsupported MOVE, or failed initial discovery).
    Recoverable census limits, read errors and drift yield ``complete=False``;
    any rows returned were verified by EXAMINE, UID SEARCH and a matching
    metadata literal.
    Use a dedicated connected session, which the caller must close on return.
    """
    if not valid_uid(anchor_uidvalidity) or not valid_uid(anchor_uid):
        raise IMAPMoveError("invalid_source_identity")

    complete = True
    anchor_slot = (anchor_folder, anchor_uid)
    located: dict[tuple[str, int], tuple[MailboxFolder, int, FolderHeader]] = {}
    snapshots: list[_Snapshot] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TIME_LIMIT
    try:
        async with asyncio.timeout_at(deadline) as mandatory:
            folders = await _listing(client)
            source = listed_mailbox(folders, anchor_folder)
            target = listed_target(folders, destination_folder)
            destination_epoch, _ = await client.examine_move_folder(target, error="stale_destination")
            anchor = await _read_move_anchor(client, source, anchor_uidvalidity, anchor_uid)
            located[anchor_slot] = (source, anchor_uidvalidity, anchor)

            # Keep collisions out of any selectable result, but still inspect
            # the other mailboxes when LIST is partially ambiguous.
            candidates = []
            source_key, target_key = mailbox_wire_key(source), mailbox_wire_key(target)
            path_counts = Counter(folder.path for folder in folders)
            wire_counts = Counter(map(mailbox_wire_key, folders))
            for folder in sorted(folders, key=lambda item: (
                item.path != anchor_folder, item.path != destination_folder,
                move_source_state(item) == "protected", item.path.casefold(), item.path,
            )):
                if not folder.selectable:
                    continue
                if path_counts[folder.path] != 1 or wire_counts[mailbox_wire_key(folder)] != 1:
                    complete = False
                    continue
                try:
                    folder.quoted_name()
                except ValueError:
                    complete = False
                else:
                    candidates.append(folder)
            complete &= len(candidates) <= MAX_FOLDERS

            # Preserve the original full census for every folder that fits.
            # Targeted searches may spend only what remains after that census.
            remaining = MAX_HEADERS - 1
            sparse = []
            for folder in candidates[:MAX_FOLDERS]:
                key = mailbox_wire_key(folder)
                try:
                    validity, count = await client.examine_move_folder(folder)
                    if key == target_key and validity != destination_epoch:
                        raise IMAPMoveError("stale_destination")
                    if key == source_key and validity != anchor_uidvalidity:
                        located.pop(anchor_slot, None)
                        complete = False
                        continue
                    if not count and key == source_key:
                        await _retain_confirmed_anchor(client, located, anchor_slot, validity)
                        complete = False
                        continue
                    allowed = remaining + (key == source_key)
                    if count > allowed:
                        complete = False
                        sparse.append(_SparseMailbox(folder, (validity, count)))
                        continue
                    uids = await client.search_move_uids(limit=allowed)
                    if key == source_key and anchor_uid not in uids:
                        located.pop(anchor_slot, None)
                    if len(uids) != count or (key == source_key and anchor_uid not in uids):
                        complete = False
                        continue
                    snapshot = _Snapshot(folder, validity, uids)
                    snapshots.append(snapshot)
                    pending = sorted(uids - ({anchor_uid} if key == source_key else set()))
                    remaining -= len(pending)
                    for index in range(0, len(pending), 50):
                        try:
                            snapshot.headers.extend(await client.fetch_move_headers(set(pending[index:index + 50])))
                        except TimeoutError:
                            raise
                        except (IMAPMoveError, *_REMOTE_ERRORS):
                            complete = False
                except TimeoutError:
                    raise
                except IMAPMoveError as exc:
                    if exc.code == "stale_destination":
                        raise
                    complete = False
                except _REMOTE_ERRORS:
                    complete = False

            # A second pass detects changes during the census, not just an
            # EXISTS count match (replace-by-new-UID can preserve the count).
            for snapshot in snapshots:
                folder = snapshot.folder
                key = mailbox_wire_key(folder)
                try:
                    validity, count = await client.examine_move_folder(folder)
                    if key == target_key and validity != destination_epoch:
                        raise IMAPMoveError("stale_destination")
                    if validity != snapshot.validity:
                        if key == source_key:
                            located.pop(anchor_slot, None)
                        complete = False
                        continue
                    if count != len(snapshot.uids):
                        if key == source_key:
                            await _retain_confirmed_anchor(client, located, anchor_slot, validity)
                        complete = False
                        continue
                    uids = await client.search_move_uids(limit=len(snapshot.uids))
                    if uids != snapshot.uids:
                        if key == source_key and anchor_uid not in uids:
                            located.pop(anchor_slot, None)
                        complete = False
                        continue
                    for header in snapshot.headers:
                        located[(folder.path, header.uid)] = (folder, validity, header)
                except TimeoutError:
                    raise
                except IMAPMoveError as exc:
                    if exc.code == "stale_destination":
                        raise
                    complete = False
                except _REMOTE_ERRORS:
                    complete = False

            baseline = None
            if sparse and anchor_slot in located and remaining and not source.by_cargo:
                # Budget includes opening/closing the auxiliary connection.
                # The primary session must remain usable for mandatory final checks.
                now = loop.time()
                if now < deadline:
                    baseline = _exact_closure(anchor_slot, {slot: record[2] for slot, record in located.items()})
                if baseline is not None and len(baseline) < MAX_ROWS and loop.time() < deadline:
                    # Allow at most 3 additional seconds, only on the optional path.
                    # Charge the primary session for its own work, not probe I/O;
                    # the request-level timeout still applies to both connections.
                    probe_start = loop.time()
                    mandatory.reschedule(deadline + SPARSE_TIME_LIMIT)
                    try:
                        async with asyncio.timeout_at(probe_start + SPARSE_TIME_LIMIT), client.move_probe_session() as probe:
                            await _discover_sparse_members(
                                probe, sparse, anchor_slot, located, headers_left=remaining,
                                target_key=target_key, destination_epoch=destination_epoch,
                            )
                    except IMAPMoveError as exc:
                        if exc.code == "stale_destination":
                            raise
                    except _REMOTE_ERRORS:
                        # No rollback of observed drift; only verified rows were added.
                        pass
                    finally:
                        if not mandatory.expired():
                            mandatory.reschedule(deadline + min(SPARSE_TIME_LIMIT, loop.time() - probe_start))

            current = await _listing(client)
            try:
                current_target = listed_target(current, destination_folder)
            except IMAPMoveError as exc:
                if exc.code == "folder_unavailable":
                    raise IMAPMoveError("stale_destination") from exc
                raise
            final_epoch, _ = await client.examine_move_folder(current_target, error="stale_destination")
            if final_epoch != destination_epoch or mailbox_wire_key(current_target) != target_key:
                raise IMAPMoveError("stale_destination")
            if Counter(map(_folder_signature, current)) != Counter(map(_folder_signature, folders)):
                complete = False
                for slot, (folder, _, _) in list(located.items()):
                    try:
                        current_folder = listed_mailbox(current, folder.path)
                    except IMAPMoveError:
                        located.pop(slot)
                    else:
                        if _folder_signature(folder) != _folder_signature(current_folder):
                            located.pop(slot)
    except _REMOTE_ERRORS as exc:
        raise IMAPMoveError("imap_unavailable") from exc

    headers = {slot: record[2] for slot, record in located.items()}
    exact = _exact_closure(anchor_slot, headers)
    complete = complete and bool(exact) and not _heuristics_may_differ(source, exact, headers)
    # Sparse links can add slots even from the census, but must not displace
    # the original verified closure. Final drift checks still apply to both.
    ordered = sorted(exact, key=lambda item: (
        baseline is not None and item not in baseline,
        item != anchor_slot, item[0].casefold(), item[0], -item[1],
    ))
    rows = []
    for slot in ordered[:MAX_ROWS]:
        folder, validity, header = located[slot]
        rows.append(_preview_row(folder, validity, header, target_key))
    return {
        "destination_uidvalidity": destination_epoch, "complete": complete and len(ordered) <= MAX_ROWS, "rows": rows,
    }


async def preflight_thread_move(
    client: IMAPClient, *, rows: list[dict], destination_folder: str, destination_uidvalidity: int,
) -> None:
    """Check every exact selected row before the first write, or raise IMAPMoveError.

    Only server-owned, explicitly approved rows should be passed. A selected
    source's role must still match the preview; changing to Sent never adds
    permission. This is read-only and not a transaction; each actual MOVE
    rechecks its source and destination, and must not be retried if uncertain.
    """
    if not valid_uid(destination_uidvalidity):
        raise IMAPMoveError("stale_destination")
    if not 1 <= len(rows) <= MAX_ROWS:
        raise IMAPMoveError("invalid_source_identity")
    expected: dict[str, tuple[int, str, set[int]]] = {}
    for row in rows:
        path, validity, uid, state = (row.get(key) for key in ("folder", "uid_validity", "uid", "state"))
        if not isinstance(path, str) or not path or not valid_uid(validity) or not valid_uid(uid):
            raise IMAPMoveError("invalid_source_identity")
        if state not in ("eligible", "sent_opt_in"):
            raise IMAPMoveError("protected_source")
        epoch, role, uids = expected.setdefault(path, (validity, state, set()))
        if validity != epoch or state != role or uid in uids:
            raise IMAPMoveError("invalid_source_identity")
        uids.add(uid)

    try:
        async with asyncio.timeout(TIME_LIMIT):
            folders = await _listing(client)
            target = listed_target(folders, destination_folder)
            target_key = mailbox_wire_key(target)
            sources = {}
            for path, (_, role, _) in expected.items():
                source = listed_mailbox(folders, path)
                if mailbox_wire_key(source) == target_key:
                    raise IMAPMoveError("same_folder")
                if move_source_state(source) != role:
                    raise IMAPMoveError("protected_source")
                sources[path] = source
            epoch, _ = await client.examine_move_folder(target, error="stale_destination")
            if epoch != destination_uidvalidity:
                raise IMAPMoveError("stale_destination")
            for path, (validity, _, uids) in expected.items():
                epoch, _ = await client.examine_move_folder(sources[path])
                if epoch != validity or await client.search_move_uids(uids) != uids:
                    raise IMAPMoveError("stale_source")
    except _REMOTE_ERRORS as exc:
        raise IMAPMoveError("imap_unavailable") from exc
