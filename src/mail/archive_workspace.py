"""Coverage and thread headers from the single archive worker's last complete scan."""

import asyncio
import hashlib
import json
import re
import secrets
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import func, literal, or_, select, union_all

from src.config import settings
from src.db.archive_models import ArchivedFolderMembership, EmailMailbox, ExcludedMailbox, PhysicalArchiveFolder
from src.mail.message_marks import account_key
from src.mail.physical_folders import local_folders
from src.db.compose import ComposeDraft
from src.mail.folders import MailboxFolder
from src.db.models import Email
from src.mail.folder_browse import FOLDER_WINDOW, FolderHeader, group_headers, normalize_subject
from src.mail.reader_headers import UNKNOWN_HEADERS, read_archived_headers


# The live reader is also available for archives exceeding the in-process budget.
MAX_LOCATIONS = 50_000
MAX_HEADER_BYTES = 32 * 1024 * 1024
LARGE_INDEX_LIMITS = (120_000, 128 * 1024 * 1024)


def account(db, storage, client=None):
    return (db.get_bind(), getattr(client, "host", settings.imap_host).casefold(),
            getattr(client, "port", settings.imap_port), getattr(client, "username", settings.imap_user),
            settings.imap_move_enabled, Path(storage).resolve())


@dataclass(frozen=True, slots=True)
class FolderCoverage:
    validity: int
    total: int
    unread: int
    digest: bytes
    # Older, deliberately unindexed messages still count in the server view.
    outside_unread: int = 0

    @classmethod
    def from_headers(cls, validity, headers):
        return cls.from_unread_flags(validity, ((uid, header.unread) for uid, header in headers.items()))

    @classmethod
    def from_unread_flags(cls, validity, flags):
        digest = hashlib.sha256()
        unread = 0
        flags = sorted(flags)
        for uid, is_unread in flags:
            digest.update(uid.to_bytes(4, "big"))
            digest.update(bytes((is_unread,)))
            unread += is_unread
        return cls(validity, len(flags), unread, digest.digest())


async def confirmed_sent_links(db, rows, reported=None):
    """Relate a confirmed Sent copy to its source even if the source had no Message-ID."""
    messages = {}
    for row in rows:
        own = (reported or {}).get(row.id, (row.message_id,))[0]
        if own and row.folder is not None:
            key = (own, row.folder)
            # Conflicting originals in the same folder cannot identify a unique sent copy.
            if messages.setdefault(key, row.id) != row.id:
                messages[key] = None
    receipts = await db.stream(select(
        ComposeDraft.source_archive_id, ComposeDraft.message_id, ComposeDraft.sent_folder,
    ).where(ComposeDraft.status == "sent", ComposeDraft.source_archive_id.is_not(None))
        .execution_options(yield_per=256))
    links = []
    try:
        async for source, mid, folder in receipts:
            sent = messages.get((mid, folder))
            if sent is not None:
                links.append((source, sent))
    finally:
        await receipts.close()
    return links


class ArchiveIndex:
    def __init__(self, rows, folders, reported, storage, salt, sent_links=(), *, prior=None):
        self.salt = salt
        self.locations = {}
        self.by_folder = {}
        self.live_uids = {}
        self.unread = Counter()
        for row in rows:
            self.locations.setdefault(row.id, []).append(row)
            if row.folder is not None:
                members = self.by_folder.setdefault(row.folder, {})
                if row.id not in members:
                    members[row.id] = row
                    self.unread[row.folder] += not row.is_read
                if row.uid is not None:
                    self.live_uids.setdefault(row.folder, {})[row.uid] = row
        server_paths = {folder.path for folder in folders if folder.selectable}
        retained_paths = self.by_folder.keys() - server_paths
        delimiter = next((f.delimiter for f in folders if f.delimiter), None)
        self.folders = tuple(f for f in folders if f.path not in retained_paths) + tuple(
            MailboxFolder(path, delimiter, True) for path in sorted(retained_paths)
        )
        folders = self.folders
        messages = [locations[0] for locations in self.locations.values()]
        own_ids = {i: fields[0] for i, fields in reported.items()}
        self.sent_dates = {i: fields[1] for i, fields in reported.items() if fields[1] is not None}
        unknown = []
        for row in messages:
            if row.id not in own_ids:
                if re.fullmatch(r"<[^<>\s]+>", row.message_id):
                    own_ids[row.id] = row.message_id
                else:
                    unknown.append(row)
        # Detached sha256-keyed originals may have a missing or reused Message-ID.
        # Their References alone cannot distinguish the two cases.
        if unknown:
            verified = read_archived_headers(storage, [r.raw_archive_path for r in unknown])
            for row, header in zip(unknown, verified, strict=True):
                if header != UNKNOWN_HEADERS or header.own_id:
                    own_ids[row.id] = header.own_id
                if header.sent_at:
                    self.sent_dates[row.id] = header.sent_at
        self.own_ids = own_ids
        self._sent_links = tuple(sent_links)
        if prior is not None and self._reuse_groups(prior):
            return
        duplicates = {key for key, count in Counter(v for v in own_ids.values() if v).items() if count > 1}
        headers = []
        no_topic = set()
        unresolved = set()
        for row in messages:
            ids = row.imap_identifiers or ()
            if row.id not in own_ids:
                unresolved.update(ids)
            else:
                unresolved.update(i for i in ids if i in duplicates and i != own_ids[row.id])
        uncertain = set()
        fingerprints = {}
        self.title_headers = {}
        for row in messages:
            own = own_ids.get(row.id)
            ids = tuple(dict.fromkeys((*row.imap_identifiers, own))) if row.imap_identifiers else (own,)
            if row.id not in own_ids or unresolved.intersection(ids):
                uncertain.add(row.id)
            ids = tuple(i for i in ids if i and i not in duplicates)
            if row.id not in own_ids:
                ids = ()  # No verifiable identity for this detached digest-keyed original.
            if row.id not in own_ids or (own in duplicates and not ids):
                no_topic.add(row.id)
            header = FolderHeader(row.id, row.subject or "(Без темы)", row.sender, row.received_at,
                                  not row.is_read, own if own not in duplicates else None, ids)
            self.title_headers[row.id] = header
            headers.append(header)
            fingerprints[row.id] = self._fingerprint(row.id)
        # A cross-folder group is built once per distinct set of matching rules.
        self.groups = {}
        self.revisions = {}
        self.partial = {}
        for cargo in {folder.by_cargo for folder in folders if folder.selectable}:
            by_member = {}
            revisions = {}
            partial = set()
            for group in group_headers(headers, by_cargo=cargo, no_topic_match=no_topic, sent_links=self._sent_links):
                ids = tuple(header.uid for header in group)
                by_member.update(dict.fromkeys(ids, ids))
                if uncertain.intersection(ids):
                    partial.add(ids[0])
                revisions[ids[0]] = self._version(ids, ids[0] in partial, fingerprints)
            self.groups[cargo] = by_member
            self.revisions[cargo] = revisions
            self.partial[cargo] = partial
        self.anchors = {folder.path: self._anchors(folder) for folder in folders if folder.selectable}

    def _fingerprint(self, email_id):
        row = self.locations[email_id][0]
        header = self.title_headers[email_id]
        aliases = [(r.folder, r.uid_validity, r.uid, r.is_read) for r in self.locations[email_id]]
        sent = self.sent_dates.get(email_id)
        identity = (email_id, row.subject, row.sender, row.received_at.isoformat(), sent.isoformat() if sent else None,
                    row.raw_archive_path, header.message_id, header.identifiers, aliases, row.follow_up,
                    getattr(row, "is_favorite", False), getattr(row, "is_important", False),
                    getattr(row, "flag_version", None))
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).digest()

    def _version(self, ids, partial, fingerprints):
        version = hashlib.blake2b(key=self.salt, digest_size=16)
        if partial:
            version.update(b"partial")
        for i in ids:
            if i not in fingerprints:
                fingerprints[i] = self._fingerprint(i)
            version.update(fingerprints[i])
        return version.hexdigest()

    def _reuse_groups(self, prior):
        """Reuse only thread topology. The DB remains authoritative for every copy.

        Runs on the index worker. A foreground read may patch the old rows and
        revisions meanwhile, so never mutate them. publish() fences the result
        against concurrent writes with its generation check.
        """
        if (self.folders != prior.folders or self.own_ids != prior.own_ids
                or self.sent_dates != prior.sent_dates or self._sent_links != prior._sent_links
                or self.locations.keys() != prior.locations.keys()):
            return False
        changed = set()
        for mid, copies in self.locations.items():
            previous = prior.locations[mid]
            if len(copies) != len(previous):
                return False
            for row, old in zip(copies, previous):
                # load_index projects the two read flags last. A foreground
                # patch preserves column order when replacing a SQLAlchemy row.
                fields = tuple(vars(old).values()) if isinstance(old, SimpleNamespace) else old
                if row[:-2] != fields[:-2]:
                    return False
                if row[-2:] != fields[-2:]:
                    changed.add(mid)

        self.groups = prior.groups
        self.partial = prior.partial
        self.title_headers = prior.title_headers.copy()
        for mid in changed:
            self.title_headers[mid] = replace(self.title_headers[mid], unread=not self.locations[mid][0].is_read)
        # Rebind anchors to the fresh rows, including locally patched reads.
        self.anchors = {path: [self.by_folder[path][a.id] for a in anchors]
                        for path, anchors in prior.anchors.items()}
        self.revisions = {}
        fingerprints = {}
        for cargo, groups in self.groups.items():
            revisions = self.revisions[cargo] = prior.revisions[cargo].copy()
            for first in {groups[mid][0] for mid in changed}:
                revisions[first] = self._version(groups[first], first in self.partial[cargo], fingerprints)
        return True

    def members(self, path, ids):
        return [next((r for r in self.locations[i] if r.folder == path), self.locations[i][0])
                for i in ids]

    def _anchors(self, folder):
        by_member = self.groups[folder.by_cargo]
        anchors = {}
        for row in self.by_folder.get(folder.path, {}).values():
            members = by_member[row.id]
            key = members[0]
            existing = anchors.get(key)
            if existing is None or (row.received_at, row.uid or 0, row.id) > (existing.received_at, existing.uid or 0, existing.id):
                anchors[key] = row
        return sorted(anchors.values(), key=lambda row: (row.received_at, row.uid or 0, row.id), reverse=True)

    def page(self, folder, query, offset, favorites=None, *, unread_only=False):
        anchors = self.anchors[folder.path]
        by_member = self.groups[folder.by_cargo]
        if unread_only:
            unread = {row.id for row in self.by_folder.get(folder.path, {}).values() if not row.is_read}
            anchors = [a for a in anchors if not unread.isdisjoint(by_member[a.id])]
        if favorites is not None:
            anchors = [a for a in anchors if not favorites.isdisjoint(by_member[a.id])]
        if query:
            anchors = [a for a in anchors if any(
                query in normalize_subject(self.locations[i][0].subject or "")
                or query in self.locations[i][0].sender.casefold() for i in by_member[a.id]
            )]
        return len(anchors), [(a, self.members(folder.path, by_member[a.id]))
                              for a in anchors[offset:offset + FOLDER_WINDOW]]

    def selected(self, folder, requested):
        by_uid = self.live_uids.get(folder.path, {})
        if not requested.issubset(by_uid):
            return {}
        groups = self.groups[folder.by_cargo]
        ids = {i for uid in requested for i in groups[by_uid[uid].id]}
        return {row.id: row for row in self.members(folder.path, ids)}

    def revision(self, folder, email_id):
        group = self.groups[folder.by_cargo][email_id]
        return self.revisions[folder.by_cargo][group[0]]

    def incomplete(self, folder, email_id):
        return self.groups[folder.by_cargo][email_id][0] in self.partial[folder.by_cargo]

    def aliases(self, ids):
        return {
            i: [{"folder": row.folder, "uid_validity": row.uid_validity, "uid": row.uid}
                for row in self.locations[i] if row.uid is not None]
            for i in ids
        }


def archive_read_locations(email_ids=None, *, correlated=False):
    """Effective archive state per copy, including reads awaiting server confirmation."""
    retained = ArchivedFolderMembership
    live = EmailMailbox
    linked = select(
        live.email_id, live.folder, live.uid, live.uid_validity,
        or_(live.is_read, func.coalesce(retained.is_read, False)).label("is_read"),
        (retained.is_read.is_(True) & live.is_read.is_(False)).label("read_sync_pending"),
    ).outerjoin(retained, (retained.email_id == live.email_id) & (retained.folder == live.folder))
    detached = select(
        retained.email_id, retained.folder, literal(None), literal(None), retained.is_read,
        retained.last_live_epoch.is_not(None),
    ).where(~select(live.id).where(live.email_id == retained.email_id, live.folder == retained.folder).exists())
    if correlated:
        linked = linked.where(live.email_id == Email.id).correlate(Email)
        detached = detached.where(retained.email_id == Email.id).correlate(Email)
    elif email_ids is not None:
        linked = linked.where(live.email_id.in_(email_ids))
        detached = detached.where(retained.email_id.in_(email_ids))
    return union_all(linked, detached).subquery()


def read_location_order(loc):
    # An unread copy keeps the logical card unread. Pick that exact folder
    # for the read action. Among read copies a pending sync can be retried.
    return (loc.is_read, loc.read_sync_pending.desc(), loc.uid.is_(None), loc.folder, loc.uid.desc())


def archived_read_state():
    loc = archive_read_locations(correlated=True).c
    best = select(loc.is_read).order_by(loc.is_read).limit(1).scalar_subquery()
    return func.coalesce(best, Email.is_read)


async def message_read_locations(db, email_ids, *, folder=None):
    locations = archive_read_locations(email_ids)
    loc = locations.c
    rows = await db.execute(select(
        Email.id, loc.folder, loc.uid, loc.uid_validity, func.coalesce(loc.is_read, Email.is_read).label("is_read"),
        (loc.is_read.is_(True) & loc.read_sync_pending.is_(True)).label("read_sync_pending"),
    ).outerjoin(locations, loc.email_id == Email.id).where(Email.id.in_(email_ids))
      .order_by(Email.id, *read_location_order(loc)))
    preferred = {}
    aliases = {}
    for row in rows:
        # A physical search must select the matching copy, while keeping
        # all observed aliases for image consent and attachment identity.
        if folder is None or row.folder == folder:
            preferred.setdefault(row.id, row)
        if row.uid is not None:
            aliases.setdefault(row.id, []).append(dict(folder=row.folder, uid_validity=row.uid_validity, uid=row.uid))
    for copies in aliases.values():
        copies.sort(key=lambda copy: (copy["folder"], copy["uid_validity"], copy["uid"]))
    return preferred, aliases


async def load_index(db, folders, coverage, reported, storage, salt, *, prior=None):
    locations = archive_read_locations()
    # Keep existing servers within the original memory budget. The larger
    # profile must be selected by the operator before starting this process.
    max_rows, header_bytes = (LARGE_INDEX_LIMITS if settings.mail_archive_index_profile == "large"
                              else (MAX_LOCATIONS, MAX_HEADER_BYTES))
    # Keep is_read and read_sync_pending last for ArchiveIndex._reuse_groups.
    query = select(
        Email.id, Email.subject, Email.sender, Email.received_at, Email.message_id, Email.imap_identifiers,
        Email.raw_archive_path, Email.archive_trashed_at, Email.follow_up, Email.flag_version,
        Email.is_favorite, Email.is_important,
        locations.c.folder, locations.c.uid, locations.c.uid_validity,
        func.coalesce(locations.c.is_read, Email.is_read).label("is_read"), locations.c.read_sync_pending,
    ).select_from(Email).outerjoin(locations, locations.c.email_id == Email.id).where(
        or_(locations.c.email_id.is_not(None), Email.raw_archive_path.is_not(None)),
    ).order_by(Email.id, locations.c.folder, locations.c.uid.desc()).limit(max_rows + 1)
    rows = []
    byte_count = 0
    actual = {}
    scanned = 0
    stream = await db.stream(query.execution_options(yield_per=256))
    try:
        async for row in stream:
            identifiers = row.imap_identifiers or ()
            if not isinstance(identifiers, (list, tuple)) or not all(isinstance(s, str) for s in identifiers):
                return None
            # Include a fixed allowance for Python rows, links and index entries.
            byte_count += 512 + sum(4 * len(value or "") for value in (
                row.subject, row.sender, row.message_id, row.folder, row.raw_archive_path, row.flag_version, *identifiers,
            ))
            scanned += 1
            if scanned > max_rows or byte_count > header_bytes:
                return None
            if row.uid is not None and coverage is not None:
                marker = coverage.get(row.folder)
                if marker is None or marker.validity != row.uid_validity:
                    return None
                actual[row.folder] = actual.get(row.folder, 0) + 1
            if row.archive_trashed_at is None:
                rows.append(row)
    finally:
        await stream.close()
    if coverage is not None:
        excluded = await db.execute(select(
            ExcludedMailbox.folder, ExcludedMailbox.uid_validity, func.count(),
        ).where(ExcludedMailbox.account == account_key()).group_by(
            ExcludedMailbox.folder, ExcludedMailbox.uid_validity))
        for path, epoch, count in excluded:
            if path in coverage and coverage[path].validity == epoch:
                actual[path] = actual.get(path, 0) + count
        if any(actual.get(path, 0) != marker.total for path, marker in coverage.items()):
            return None
    links = await confirmed_sent_links(db, rows, reported)
    paths = {f.path for f in folders}
    extra_folders = [f for f in await local_folders(db) if f.path not in paths]
    return await asyncio.to_thread(ArchiveIndex, rows, [*folders, *extra_folders], reported, storage, salt, links, prior=prior)


@dataclass(frozen=True, slots=True)
class ArchiveSnapshot:
    identity: tuple
    folders: tuple
    move_enabled: bool
    coverage: dict
    synced_at: datetime
    index: ArchiveIndex | None


class WorkspaceArchive:
    def __init__(self):
        self.snapshot = None
        self.generation = 0
        self._local_snapshot = None
        self._load_lock = asyncio.Lock()
        self._created_imap = {}
        # A user may move mail between two other folders while new UIDs
        # have already been committed but the next catalog is still pending.
        self.pending_coverage = set()

    def remember_imap_creation(self, db, folder):
        self._created_imap[(account(db, settings.mail_storage_path), folder.path)] = folder

    def pending_imap_folders(self, db):
        identity = account(db, settings.mail_storage_path)
        return [f for (key, _), f in self._created_imap.items() if key == identity]

    def verified_catalog(self, db):
        snapshot = self.snapshot
        if settings.mail_sync_on_start and snapshot and snapshot.identity == account(db, settings.mail_storage_path):
            return snapshot
        return None

    def current(self, db):
        snapshot = self.verified_catalog(db)
        return snapshot if snapshot and snapshot.index is not None else None

    async def for_read(self, db, *, allow_cold=False, require_committed=False):
        """Use persisted archive membership when a live scan cannot describe the archive."""
        if not settings.mail_sync_on_start and not allow_cold:
            return None
        identity = account(db, settings.mail_storage_path)
        async with self._load_lock:
            current = self.current(db)
            if self.snapshot and self.snapshot.identity != identity:
                return None
            if not current and self._local_snapshot and self._local_snapshot.identity == identity:
                current = self._local_snapshot
            # A scanner commits individual originals before publishing the catalog.
            # Writers holding the archive commit lock can recheck those rows without
            # advertising partial coverage to readers or consuming pending changes.
            provisional = require_committed and bool(self.pending_coverage)
            if current:
                if not provisional:
                    return current
                salt = current.index.salt if current.index else secrets.token_bytes(16)
                index = await load_index(db, current.folders, None, {}, identity[-1], salt)
                return replace(current, index=index, coverage={}, move_enabled=False)
            generation = self.generation
            membership = ArchivedFolderMembership
            live_matches = select(EmailMailbox.id).where(
                EmailMailbox.email_id == membership.email_id, EmailMailbox.folder == membership.folder,
            ).exists()
            has_local_state = await db.scalar(select(or_(
                select(Email.id).where(Email.archive_trashed_at.is_not(None)).exists(),
                select(ExcludedMailbox.uid).where(ExcludedMailbox.account == account_key()).exists(),
                select(membership.email_id).where(~live_matches).exists(),
                select(PhysicalArchiveFolder.path).exists(),
            )))
            if not has_local_state and not allow_cold:
                return None
            paths = (await db.scalars(select(membership.folder).distinct().order_by(membership.folder))).all()
            # Use the same cargo grouping as the stored-folder reader when LIST
            # metadata is unavailable after a restart.
            folders = []
            for path in paths:
                delimiter = next((sep for sep in ("/", ".") if MailboxFolder(path, sep, True).by_cargo), None)
                folders.append(MailboxFolder(path, delimiter, True))
            folders = tuple(folders)
            index = await load_index(db, folders, None, {}, identity[-1], secrets.token_bytes(16))
            local = ArchiveSnapshot(identity, folders, False, {}, datetime.now(UTC), index)
            if not provisional and generation == self.generation:
                self._local_snapshot = local
            return local

    def invalidate(self):
        # A mailbox mutation may affect conversations in several folders.
        self.generation += 1
        self.snapshot = None
        self._local_snapshot = None

    def sent_copy_confirmed(self, folder):
        # A scan may already have seen the new UID before its receipt was
        # committed. Keep serving the last verified folders, but ensure the
        # next scan rebuilds conversation links even for that same UID set.
        self.generation += 1
        if self.snapshot and (marker := self.snapshot.coverage.get(folder)):
            self.snapshot.coverage[folder] = replace(marker, digest=b"")

    def follow_up_changed(self, email_id):
        # A writer can race a background index build. Only an index built
        # after this commit may supersede these targeted revision changes.
        self.generation += 1
        for snapshot in (self.snapshot, self._local_snapshot):
            if snapshot is None or snapshot.index is None:
                continue
            index = snapshot.index
            for cargo, groups in index.groups.items():
                if group := groups.get(email_id):
                    index.revisions[cargo][group[0]] = secrets.token_hex(16)

    def read_changed(self, email_id, folders, *, uid=None, pending=(), is_read=True):
        """Patch cached headers without rebuilding every thread on each click."""
        self.follow_up_changed(email_id)  # Bump all containing thread revisions.
        for snapshot in (self.snapshot, self._local_snapshot):
            if snapshot is None or snapshot.index is None:
                continue
            index = snapshot.index
            for i, row in enumerate(index.locations.get(email_id, ())):
                folder = row.folder
                sync_pending = (folder, row.uid) in pending
                if folder not in folders or (uid is not None and row.uid != uid):
                    continue
                if row.is_read == is_read and bool(row.read_sync_pending) == sync_pending:
                    continue
                fields = vars(row) if isinstance(row, SimpleNamespace) else row._mapping
                updated = SimpleNamespace(**fields)
                updated.read_sync_pending = sync_pending
                updated.is_read = is_read
                index.locations[email_id][i] = updated
                if folder is not None and index.by_folder.get(folder, {}).get(email_id) is row:
                    index.by_folder[folder][email_id] = updated
                    index.unread[folder] += int(not is_read) - int(not row.is_read)
                if row.uid is not None:
                    index.live_uids[folder][row.uid] = updated
                    if marker := snapshot.coverage.get(folder):
                        # A full scan must revalidate the changed flag digest,
                        # even if another client reverses this write first.
                        snapshot.coverage[folder] = replace(marker, digest=b"")
                if i == 0:
                    index.title_headers[email_id] = replace(index.title_headers[email_id], unread=not is_read)

    async def refresh_visibility(self, db, *, moved_folders=()):
        """Rebuild from the last verified catalog after a local trash or restore."""
        async with self._load_lock:
            previous = self.verified_catalog(db) if moved_folders else self.current(db)
            local = self._local_snapshot
            self.invalidate()
            generation = self.generation
            if previous is not None:
                coverage = dict(previous.coverage)
                # Recount both sides of COPYUID and any partial imports. Never
                # promote an unverified epoch or catalog into a live snapshot.
                for path in set(moved_folders) | self.pending_coverage.intersection(coverage):
                    epoch = coverage[path].validity
                    flags = await db.execute(select(EmailMailbox.uid, ~EmailMailbox.is_read).where(
                        EmailMailbox.folder == path, EmailMailbox.uid_validity == epoch,
                    ))
                    excluded = await db.execute(select(ExcludedMailbox.uid, ~ExcludedMailbox.is_read).where(
                        ExcludedMailbox.account == account_key(), ExcludedMailbox.folder == path,
                        ExcludedMailbox.uid_validity == epoch))
                    marker = FolderCoverage.from_unread_flags(epoch, [*flags, *excluded])
                    marker = replace(marker, outside_unread=coverage[path].outside_unread)
                    # Rebuild with the scanner's authoritative dates and IDs later.
                    coverage[path] = replace(marker, digest=b"") if path in self.pending_coverage else marker
                # Filing or changing visibility affects locations, not the
                # original's own Message-ID or Date used for thread ordering.
                if previous.index is None:
                    # The verified UID catalog remains usable above the UI's index limit.
                    self.snapshot = replace(previous, coverage=coverage, synced_at=datetime.now(UTC))
                    return
                prior_headers = {i: (own, previous.index.sent_dates.get(i))
                                 for i, own in previous.index.own_ids.items()}
                await self.publish(db, previous.identity, generation, previous.folders,
                                   previous.move_enabled, coverage, prior_headers, verified_catalog=False)
            elif local is not None and local.identity == account(db, settings.mail_storage_path):
                index = await load_index(db, local.folders, None, {}, local.identity[-1], secrets.token_bytes(16))
                if generation == self.generation:
                    self._local_snapshot = ArchiveSnapshot(local.identity, local.folders, False, {},
                                                           local.synced_at, index)

    async def publish(self, db, identity, generation, folders, move_enabled, coverage, reported=None, *,
                      verified_catalog=True, membership_changed=False):
        if generation != self.generation:
            return False
        previous = self.snapshot
        folders = tuple(folders)
        # MailboxFolder equality intentionally ignores kind, flags and wire spelling;
        # those fields still affect presentation, identity and MOVE eligibility.
        def catalog(items):
            return [(f.path, f.delimiter, f.selectable, f.kind, f.flags, f.wire_name) for f in items]

        same_catalog = (not membership_changed and previous is not None and previous.identity == identity
                        and previous.move_enabled == move_enabled and catalog(previous.folders) == catalog(folders))
        unchanged = same_catalog and previous.coverage == coverage
        if unchanged:
            index = previous.index
        else:
            salt = (previous.index.salt if previous and previous.identity == identity and previous.index
                    else secrets.token_bytes(16))
            prior = None
            if (same_catalog and verified_catalog and not self.pending_coverage
                    and previous.coverage.keys() == coverage.keys()
                    and all((old := previous.coverage[path]).validity == marker.validity and old.total == marker.total
                            for path, marker in coverage.items())):
                prior = previous.index
            index = await load_index(db, folders, coverage, reported or {}, identity[-1], salt, prior=prior)
        if generation == self.generation:
            self._local_snapshot = None
            self.snapshot = ArchiveSnapshot(identity, folders, move_enabled, coverage, datetime.now(UTC), index)
            if verified_catalog:
                self.pending_coverage.clear()
                self._created_imap = {key:f for key, f in self._created_imap.items() if key[0] != identity}
            return not unchanged
        return False


workspace_archive = WorkspaceArchive()
