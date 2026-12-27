"""Coalesce saved editor revisions and mirror them to this owner's IMAP Drafts.

The compose database remains authoritative. Never enqueue SMTP work here.
Only small, private IMAP receipts are kept next to the owner's mail storage.
"""
import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import logging
import os
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from src.config import settings
from src.db.compose import ComposeDraft
from src.mail import compose_service, draft_imap
from src.mail.compose_signature import signed_body
from src.mail.import_policy import read_import_policy
from src.mail.message_marks import owner_key
from src.mail.owner_work_profile import read_private, write_private

log = logging.getLogger(__name__)
SETTLE = timedelta(seconds=3)
# Retain a copy while delivery is preparing, in progress or uncertain.
DELIVERED = {"sent", "copy_pending", "copying", "copy_unknown", "unknown_closed"}


class Receipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: int = Field(ge=2)
    message_id: str = Field(pattern=r"^<draft-[a-f0-9]{32}@mail-agent\.invalid>$")
    folder: str = Field(min_length=1, max_length=1024)
    epoch: int = Field(gt=0, le=4294967295)
    uid: int | None = Field(default=None, gt=0, le=4294967295)


class Copies(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    empty: int | None = None
    current: Receipt | None = None
    pending: Receipt | None = None

    def complete(self, version):
        return not self.pending and (self.empty == version or (self.current and self.current.version == version))


def directory(root):
    return Path(root) / ".draft-copies" / owner_key()


def _receipts(root):
    folder = directory(root)
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("Invalid receipt location")
    entries = {}
    for path in folder.glob("*.json"):
        try:
            key = str(UUID(path.stem))
        except ValueError:
            continue
        try:
            entries[key] = Copies.model_validate_json(read_private(path))
        except FileNotFoundError:
            continue
        except (ValueError, OSError) as exc:
            # Do not recreate an IMAP copy if its previous identity is unknown.
            entries[key] = None
            log.warning("Unreadable draft receipt (%s)", type(exc).__name__)
    return entries


def mirrored_uids(root, folder, epoch, headers):
    """Only skip the editor's exact copy, including a single pending APPEND."""
    receipts = [r for entry in _receipts(root).values() if entry
                for r in (entry.current, entry.pending) if r and r.folder == folder and r.epoch == epoch]
    matches = set()
    for receipt in receipts:
        uid = receipt.uid
        if uid is None:
            # The server may have accepted APPEND before its UID reached the worker.
            candidates = [i for i, h in headers.items() if h.message_id == receipt.message_id]
            if len(candidates) == 1:
                matches.add(candidates[0])
        elif uid in headers and headers[uid].message_id == receipt.message_id:
            matches.add(uid)
    return matches


def _record(path, entry):
    if entry is None:
        path.unlink(missing_ok=True)
    else:
        write_private(path, entry.model_dump_json().encode())
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def _exclusive(root):
    # A single local worker on Windows. The Linux deployment can use multiple
    # processes sharing the same archive volume, including during a restart.
    folder = directory(root)
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("Invalid receipt location")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        yield True
        return
    import fcntl
    with (folder / ".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def has_content(draft, signature):
    # Version 1 is prefilled by the editor (including quotes and signatures).
    if draft.version <= 1:
        return False
    if draft.uploads or draft.attachment_ids:
        return True
    content = draft.body.strip()
    if content and content != signature.strip():
        return True
    return draft.mode == "new" and bool(draft.subject.strip() or draft.to or draft.cc or draft.bcc)


async def _live_version(db, key):
    return await db.scalar(select(ComposeDraft.version).where(
        ComposeDraft.owner == owner_key(), ComposeDraft.id == key, ComposeDraft.status == "draft"))


async def _retire(client, folder, epoch, receipt):
    try:
        await draft_imap.retire_copy(client, folder, epoch, receipt)
    except draft_imap.StaleReceipt:
        log.warning("IMAP draft identity changed. Leaving the external copy untouched.")


async def _sync_one(db, path, entry, version):
    key = path.stem
    raw = None
    if version is not None:
        draft = await db.scalar(select(ComposeDraft).where(
            ComposeDraft.owner == owner_key(), ComposeDraft.id == key,
            ComposeDraft.status == "draft", ComposeDraft.version == version))
        if not draft:
            return
        if has_content(draft, await signed_body(db)):
            marker = (entry.pending.message_id if entry.pending and entry.pending.version == version
                      else f"<draft-{uuid4().hex}@mail-agent.invalid>")
            raw = await compose_service.prepare_draft_copy(db, draft, marker)
        await db.rollback()  # do not hold a database transaction while awaiting IMAP
    if raw is None and not (entry.current or entry.pending):
        await asyncio.to_thread(_record, path, Copies(empty=version) if version else None)
        return
    async with compose_service._imap() as client:
        folder, epoch = await draft_imap.open_drafts(client)
        if entry.pending and (entry.pending.folder != folder.path or entry.pending.epoch != epoch):
            # A different UID epoch is never a continuation of an interrupted write.
            entry.pending = None
            await asyncio.to_thread(_record, path, entry)
            return  # rebuild MIME and its fresh Message-ID together on the next pass
        if entry.pending and (not raw or entry.pending.version != version):
            # Recover a lost acknowledgement before superseding its token. Keep
            # the last known good copy until the replacement is confirmed.
            if raw:
                uid = await draft_imap.find_copy(client, entry.pending.message_id)
                if not client.reader_identity_intact:
                    raise draft_imap.MirrorUnavailable
                if uid and entry.pending.uid in (None, uid):
                    entry.pending.uid = uid
                    if entry.current:
                        await _retire(client, folder, epoch, entry.current)
                    entry.current = entry.pending
                entry.pending = None
                await asyncio.to_thread(_record, path, entry)
                return
            await _retire(client, folder, epoch, entry.pending)
            entry.pending = None
            await asyncio.to_thread(_record, path, entry)
        if raw:
            if await _live_version(db, key) != version:
                return
            await db.rollback()
            if not entry.pending:
                entry.pending = Receipt(version=version, message_id=marker, folder=folder.path, epoch=epoch)
                await asyncio.to_thread(_record, path, entry)
            if entry.pending.uid is None:
                entry.pending.uid = await draft_imap.ensure_copy(client, folder, marker, raw)
                await asyncio.to_thread(_record, path, entry)
            elif await draft_imap.find_copy(client, marker) != entry.pending.uid:
                # The confirmed version has since been removed or replaced elsewhere.
                # Preserve the last known copy and wait for an actual new edit.
                entry.pending = None
                entry.empty = version
                await asyncio.to_thread(_record, path, entry)
                return
        if entry.current:
            await _retire(client, folder, epoch, entry.current)
        saved = Copies(current=entry.pending) if raw else Copies(empty=version) if version else None
        await asyncio.to_thread(_record, path, saved)


async def sync_drafts(sessions, root):
    policy = await asyncio.to_thread(read_import_policy, root)
    if policy is not None and not policy.drafts:
        # Leave existing server copies and receipts untouched while disabled.
        return
    with _exclusive(root) as locked:
        if not locked:
            return
        receipts = await asyncio.to_thread(_receipts, root)
        async with sessions() as db:
            rows = (await db.execute(select(
                ComposeDraft.id, ComposeDraft.status, ComposeDraft.version, ComposeDraft.updated_at,
            ).where(ComposeDraft.owner == owner_key(), ComposeDraft.status.not_in(DELIVERED)))).all()
        before = datetime.now(UTC) - SETTLE
        work = []
        for key, status, version, updated in rows:
            entry = receipts.pop(key, Copies())
            if entry is None or status != "draft" or version < 2 or entry.complete(version):
                continue
            if (updated if updated.tzinfo else updated.replace(tzinfo=UTC)) <= before:
                work.append((key, entry, version))
        # Confirmed delivery/discard removes only copies with our private receipt.
        work.extend((key, entry, None) for key, entry in receipts.items() if entry)
        failed = 0
        for key, entry, version in work:
            try:
                path = directory(root) / (str(UUID(key)) + ".json")
                async with sessions() as db, asyncio.timeout(90):
                    await _sync_one(db, path, entry, version)
            except Exception as exc:
                failed += 1
                log.warning("IMAP draft deferred (%s)", type(exc).__name__)
        return failed


async def draft_worker(sessions, root):
    while True:
        try:
            failed = await sync_drafts(sessions, root)
        except Exception as exc:
            log.warning("Draft synchronization unavailable (%s)", type(exc).__name__)
            failed = True
        await asyncio.sleep(30 if failed else 4)
