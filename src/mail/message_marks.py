"""Sparse, batched decoration of archive and live IMAP conversation rows."""
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import and_, or_, select, tuple_, update

from src.config import settings
from src.db import Email, EmailMailbox
from src.db.archive_models import LiveMailMark
from src.db.compose import ComposeDraft
from src.db.models import FollowUp


def legacy_flag_version(key: str, status: FollowUp | None) -> str:
    """Keep the original task token for untouched rows, including unmarked mail."""
    return hashlib.sha256(f"legacy-flag:{key}:{status}".encode()).hexdigest()[:32]


def task_version(row, key: str | None = None) -> str:
    return row.flag_version or legacy_flag_version(key or f"archive-{row.id}", row.follow_up)


def flag_values(previous: FollowUp | None, status: FollowUp | None):
    """Only real transitions advance the clock and invalidate outstanding proposals."""
    if previous == status:
        return {}
    now = datetime.now(UTC)
    if status is None:
        # A later import of a previously marked copy must respect this removal.
        return dict(follow_up=None, flagged_at=None, changed_at=now, flag_version=uuid4().hex)
    values = dict(follow_up=status, changed_at=now, flag_version=uuid4().hex)
    if previous is None:
        values["flagged_at"] = now
    return values


def change_flag(row: Email | LiveMailMark, status: FollowUp | None) -> bool:
    changes = flag_values(row.follow_up, status)
    for field_name, value in changes.items():
        setattr(row, field_name, value)
    return bool(changes)


async def promote_flag(db, email_id: int, pending: LiveMailMark):
    """Reconcile the UID with the archived original under the same conditional write."""
    if pending.follow_up is None and pending.changed_at is None:
        return  # Only a favorite/importance mark. No flag decision was made.
    older = Email.changed_at.is_(None)
    if pending.changed_at is not None:
        # Prefer an explicit removal on tied clocks, in either direction.
        older |= (Email.changed_at <= pending.changed_at if pending.follow_up is None
                  else Email.changed_at < pending.changed_at)
    if pending.follow_up is not None:
        # Discovering a second copy with the same status isn't a new flag event.
        older &= Email.follow_up.is_distinct_from(pending.follow_up)
    await db.execute(update(Email).where(Email.id == email_id, older).values(
        follow_up=pending.follow_up, flagged_at=pending.flagged_at,
        # A pre-upgrade UID may have no token. Never restore a legacy version.
        changed_at=pending.changed_at, flag_version=pending.flag_version or uuid4().hex,
    ).execution_options(synchronize_session=False))


def batches(values):
    values = list(values)
    for i in range(0, len(values), 250):
        yield values[i:i + 250]


def account_key():
    parts = [settings.imap_host.casefold(), settings.imap_port, settings.imap_user]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def unlinked_mark():
    """Only not-yet-imported identities may supply a pending IMAP mark."""
    mark, link = LiveMailMark, EmailMailbox
    return and_(mark.account == account_key(), ~select(link.id).where(
        link.folder == mark.folder, link.uid_validity == mark.epoch, link.uid == mark.uid).exists())


def owner_key():
    if settings.app_setup_key.get_secret_value():
        # A browser installation has one immutable owner. Attaching the first mailbox
        # later must not orphan drafts, the work profile or prior learning consent.
        name = "community-owner/v1:" + settings.app_auth_username
        return hashlib.sha256((name + ":" + settings.app_setup_key.get_secret_value()).encode()).hexdigest()
    identity = [settings.app_auth_username, settings.imap_host.casefold(), settings.imap_port, settings.imap_user]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


@dataclass
class Marks:
    favorites: set = field(default_factory=set)
    important: set = field(default_factory=set)
    tasks: dict = field(default_factory=dict)
    drafts: set = field(default_factory=set)
    aliases: dict = field(default_factory=dict)
    pending: list = field(default_factory=list)

    def summary(self, keys):
        members = {self.aliases.get(k, k) for k in keys}
        return {"favorite_count": len(members & self.favorites),
                "important_count": len(members & self.important),
                "follow_up_counts": dict(Counter(self.tasks[k] for k in members if k in self.tasks)),
                "has_draft": not members.isdisjoint(self.drafts)}


async def load_marks(db, *, owner=False, live=False):
    marks = Marks()
    marked = or_(Email.is_favorite.is_(True), Email.follow_up.is_not(None))
    for row in await db.execute(select(Email.id, Email.is_favorite, Email.follow_up).where(marked)):
        if row.is_favorite:
            marks.favorites.add(row.id)
        if row.follow_up:
            marks.tasks[row.id] = row.follow_up
    # Keep both sparse index probes independent (including on SQLite).
    marks.important.update(await db.scalars(select(Email.id).where(Email.is_important.is_(True))))
    if owner:
        unresolved = {}
        paths = []
        for aid, source in await db.execute(select(ComposeDraft.source_archive_id, ComposeDraft.source).where(
            ComposeDraft.owner == owner_key(), ComposeDraft.status == "draft", ComposeDraft.active_key.is_not(None),
        )):
            if aid is not None:
                marks.drafts.add(aid)
            elif "folder" in source:
                key = (source["folder"], source["uid_validity"], source["uid"])
                marks.drafts.add(key)
                unresolved[key] = True
                digest = source.get("sha256")
                if digest and len(digest) == 64:
                    paths.append(str(Path(settings.mail_storage_path).resolve() / digest[:2] / (digest + ".eml")))
        for batch in batches(paths):
            marks.drafts.update(await db.scalars(select(Email.id).where(Email.raw_archive_path.in_(batch))))
        for batch in batches(unresolved):
            marks.drafts.update(await db.scalars(select(EmailMailbox.email_id).where(
                tuple_(EmailMailbox.folder, EmailMailbox.uid_validity, EmailMailbox.uid).in_(batch))))
    if live:
        relevant = marks.important | marks.favorites | marks.tasks.keys() | {k for k in marks.drafts if isinstance(k, int)}
        for batch in batches(relevant):
            for row in await db.execute(select(EmailMailbox.email_id, EmailMailbox.folder, EmailMailbox.uid_validity,
                                               EmailMailbox.uid).where(EmailMailbox.email_id.in_(batch))):
                marks.aliases[row.folder, row.uid_validity, row.uid] = row.email_id
        mark = LiveMailMark
        marks.pending = (await db.scalars(select(mark).where(
            unlinked_mark(), or_(mark.is_favorite, mark.is_important, mark.follow_up.is_not(None)),
        ))).all()
        for row in marks.pending:
            key = row.folder, row.epoch, row.uid
            if row.is_favorite:
                marks.favorites.add(key)
            if row.is_important:
                marks.important.add(key)
            if row.follow_up:
                marks.tasks[key] = row.follow_up
    return marks
