"""Resolve real reply chains across folders, without storing or changing mail."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import Protocol

from aioimaplib import AioImapException

from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader, cargo_scope, movement_keys, nov_scope, topic_key
from src.mail.folders import MailboxFolder

THREAD_FOLDER_LIMIT = 24
THREAD_SEARCH_PASSES = 4


class ThreadReader(Protocol):
    async def browse_folder_messages(self, uids: set[int]) -> list[dict]: ...
    async def examine_folder(self, folder: MailboxFolder) -> tuple[int, int]: ...
    async def sender_headers(self, addresses: Iterable[str]) -> tuple[list[FolderHeader], bool]: ...
    async def movement_headers(self, terms: Iterable[str]) -> tuple[list[FolderHeader], bool]: ...
    async def find_thread_headers(self, identifiers: tuple[str, ...]) -> tuple[list[FolderHeader], bool]: ...


def thread_folders(folder: MailboxFolder, folders: list[MailboxFolder]) -> list[MailboxFolder]:
    return [folder, *sorted(
        (item for item in folders if item.selectable and item.path != folder.path),
        key=lambda item: ({"sent": 0, "inbox": 1, "trash": 3, "drafts": 3}.get(item.kind, 2), item.path.casefold()),
    )]


async def load_thread(
    client: ThreadReader, folder: MailboxFolder, folders: list[MailboxFolder], uids: set[int],
    *, source_validity: int | None = None,
    fetch_messages: Callable[[set[int]], Awaitable[list[dict]]] | None = None,
    examine_folder: Callable[[MailboxFolder], Awaitable[tuple[int, int]]] | None = None,
) -> tuple[list[dict], bool]:
    reader_fetch = fetch_messages or client.browse_folder_messages
    examine_folder = examine_folder or client.examine_folder
    partial = False

    async def fetch_messages(batch):
        nonlocal partial
        result = await reader_fetch(batch)
        # Missing/expunged UIDs and originals omitted by the preview parser
        # must not silently turn a known incomplete thread into a complete one.
        partial |= not batch.issubset(message.get("uid") for message in result)
        return result

    selected = await fetch_messages(uids)
    messages = []
    known_ids = set()
    scopes = {cargo_scope(message.get("subject", "")) for message in selected} if folder.by_cargo else None
    references = list(dict.fromkeys(item for message in selected for item in message["identifiers"]))

    seen = set()
    topics = set()

    def located(path, validity, message):
        uid = message.get("uid")
        observed = None
        if validity is not None and validity > 0 and uid is not None and uid > 0:
            observed = {"folder": path, "uid_validity": validity, "uid": uid}
        return {
            **message, "folder": path, "observed_location": observed,
            "mailbox_locations": [observed] if observed is not None else [],
        }

    def append(path, validity, message):
        own_id = message["message_id"]
        slot = (path, message.get("uid"))
        if (own_id and own_id in known_ids) or (slot[1] is not None and slot in seen):
            return
        if own_id:
            known_ids.add(own_id)
        seen.add(slot)
        messages.append(located(path, validity, message))

    for message in selected:
        append(folder.path, source_validity, message)
    if not folder.by_cargo:
        topics = {topic_key(m["subject"], m["sender"], m["message_id"], m["identifiers"]) for m in selected} - {None}
        if topics:
            try:
                headers, limited = await client.sender_headers(address for _, address in topics)
                partial |= limited
                extra = [h.uid for h in reversed(headers) if h.uid not in uids and
                         topic_key(h.subject, h.sender, h.message_id, h.identifiers) in topics]
                room = max(0, FOLDER_WINDOW - len(messages))
                partial |= len(extra) > room
                if extra[:room]:
                    for m in await fetch_messages(set(extra[:room])):
                        append(folder.path, source_validity, m)
                        references.extend(ref for ref in m["identifiers"] if ref not in references)
            except (OSError, AioImapException, ValueError):
                partial = True
    selected_subjects = [m.get("subject", "") for m in selected]
    business_terms = {v for s in selected_subjects for v in (*cargo_scope(s), nov_scope(s)) if v} if folder.by_cargo else set()
    if business_terms:
        try:
            headers, limited = await client.movement_headers(business_terms)
            partial |= limited
            # A cargo-only seed may discover its NOV in a paired subject (and vice
            # versa). Search those aliases once, without chaining through other cargo.
            seed_cargo = {cargo_scope(s) for s in selected_subjects} - {()}
            seed_nov = {nov_scope(s) for s in selected_subjects} - {""}
            aliases = set()
            for h in headers:
                cargo, nov = cargo_scope(h.subject), nov_scope(h.subject)
                if cargo in seed_cargo and nov:
                    aliases.add(nov)
                if nov in seed_nov:
                    aliases.update(cargo)
            if aliases - business_terms:
                others, limited = await client.movement_headers(aliases - business_terms)
                partial |= limited
                headers = sorted({h.uid: h for h in (*headers, *others)}.values(), key=lambda h: h.uid)
            keys = movement_keys(selected_subjects + [h.subject for h in headers])
            # Resolve from the newest selected message if wider context reveals a conflict.
            wanted = keys[len(selected) - 1]
            messages = [located(folder.path, source_validity, m) for m, k in zip(selected, keys) if k == wanted]
            known_ids = {m["message_id"] for m in messages if m["message_id"]}
            extra = [h.uid for h, k in zip(reversed(headers), reversed(keys[len(selected):]))
                     if k == wanted and h.uid not in uids]
            room = max(0, FOLDER_WINDOW - len(messages))
            partial |= len(extra) > room
            if extra[:room]:
                for m in await fetch_messages(set(extra[:room])):
                    append(folder.path, source_validity, m)
        except (OSError, AioImapException, ValueError):
            partial = True
        # Within this folder the verified shipment key defines the conversation.
        # Links in other folders still require real reply headers and a matching key.
        scopes = {cargo_scope(m.get("subject", "")) for m in messages}
        novs = {nov_scope(m.get("subject", "")) for m in messages} - {""}
        references = list(dict.fromkeys(i for m in messages for i in m["identifiers"]))
    if not references and not topics:
        return _newest_first(messages), partial

    # The source folder is searched too, to find ancestors older than the visible window.
    candidates = thread_folders(folder, folders)
    id_limit = 8
    partial |= len(candidates) > THREAD_FOLDER_LIMIT or len(references) > id_limit
    exact_refs = set(references)
    try:
        async with asyncio.timeout(10):
            for candidate in candidates[:THREAD_FOLDER_LIMIT]:
                if business_terms and candidate.path == folder.path:
                    continue
                if len(messages) >= FOLDER_WINDOW:
                    partial = True
                    break
                try:
                    validity = source_validity
                    if candidate.path != folder.path:
                        validity, count = await examine_folder(candidate)
                        if not count:
                            continue
                        if topics:
                            # Independent mail (no reply headers) joins by topic and sender in any folder.
                            found, limited = await client.sender_headers(address for _, address in topics)
                            partial |= limited
                            extra = {h.uid: h for h in reversed(found)
                                     if topic_key(h.subject, h.sender, h.message_id, h.identifiers) in topics
                                     and (not h.message_id or h.message_id not in known_ids)}
                            room = max(0, FOLDER_WINDOW - len(messages))
                            partial |= len(extra) > room
                            if room and extra:
                                for message in await fetch_messages(set(list(extra)[:room])):
                                    message["message_id"] = extra[message["uid"]].message_id
                                    append(candidate.path, validity, message)
                                    exact_refs.update(extra[message["uid"]].identifiers)
                    # A reply's own id is not in the seed's references, so walk the
                    # chain a few times: each pass can reveal the next message.
                    for _ in range(THREAD_SEARCH_PASSES):
                        if len(messages) >= FOLDER_WINDOW or not exact_refs:
                            break
                        anchors = tuple(dict.fromkeys(exact_refs))[:id_limit]
                        partial |= len(exact_refs) > id_limit
                        headers, limited = await client.find_thread_headers(anchors)
                        partial |= limited
                        matched = [
                            header for header in reversed(headers)
                            if exact_refs.intersection(header.identifiers)
                            and (scopes is None or cargo_scope(header.subject) in scopes)
                            and (not business_terms or cargo_scope(header.subject) or nov_scope(header.subject) in novs)
                            and (not header.message_id or header.message_id not in known_ids)
                            and (candidate.path != folder.path or header.uid not in uids)
                        ]
                        room = FOLDER_WINDOW - len(messages)
                        partial |= len(matched) > room
                        matched_by_uid = {header.uid: header for header in matched[:room]}
                        if not matched_by_uid:
                            break
                        for message in await fetch_messages(set(matched_by_uid)):
                            # Deduplicate by the verified header, even if a body preview is truncated.
                            header = matched_by_uid[message["uid"]]
                            message["message_id"] = header.message_id
                            append(candidate.path, validity, message)
                            exact_refs.update(header.identifiers)
                except (OSError, AioImapException, ValueError):
                    partial = True
    except TimeoutError:
        partial = True
    return _newest_first(messages), partial


def _newest_first(messages):
    return sorted(
        messages,
        key=lambda item: (item["sent_at"] or item["received_at"] or datetime.min.replace(tzinfo=UTC), item["uid"]),
        reverse=True,
    )
