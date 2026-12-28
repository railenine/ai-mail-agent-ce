"""Compact, versioned projection of the archive for offline replicas."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import time

from sqlalchemy import select, text

from src.db import ArchivedFolderMembership, Email, EmailMailbox
from src.mail.attachment_indicators import has_attachments
from src.mail.message_marks import owner_key, task_version

RETENTION = 7 * 86400
BATCH = 400


async def _project(db, ids):
    # No bodies, MIME originals or live mailbox traffic on the cursor route.
    folders = defaultdict(set)
    unread = set()
    retained = {}
    live = set()
    for key, path, read in await db.execute(select(
        ArchivedFolderMembership.email_id, ArchivedFolderMembership.folder, ArchivedFolderMembership.is_read,
    ).where(ArchivedFolderMembership.email_id.in_(ids))):
        retained[key, path] = read
        folders[key].add(path)
    for key, path, read in await db.execute(select(
        EmailMailbox.email_id, EmailMailbox.folder, EmailMailbox.is_read,
    ).where(EmailMailbox.email_id.in_(ids))):
        folders[key].add(path)
        live.add((key, path))
        if not read and not retained.get((key, path), False):
            unread.add(key)
    unread.update(key for (key, path), read in retained.items() if not read and (key, path) not in live)
    result = {}
    for row in await db.execute(select(
        Email.id, Email.is_read, Email.is_favorite, Email.is_important, Email.follow_up,
        Email.flag_version, Email.attachments_metadata, Email.raw_archive_path.is_not(None).label("original"),
    ).where(Email.id.in_(ids), Email.archive_trashed_at.is_(None))):
        paths = folders[row.id]
        if paths or row.original:
            result[row.id] = json.dumps(dict(
                folders=sorted(paths), unread=row.id in unread if paths else not row.is_read,
                is_favorite=row.is_favorite, is_important=row.is_important, follow_up=row.follow_up,
                follow_up_version=task_version(row), has_attachments=has_attachments(row.attachments_metadata),
            ), ensure_ascii=False, separators=(",", ":"))
    return result


async def _flush(db, version, now):
    # Delete before reading the projection. A concurrent writer either
    # precedes this claim, or leaves a fresh dirty row for the next poll.
    # Rollback also rolls back the claim. Never order commits by a sequence.
    dirty = dict((await db.execute(text(
        "DELETE FROM archive_sync_dirty RETURNING email_id, structural"
    ))).tuples().all())
    rules = dirty.pop(0, False)
    if dirty:
        version += 1
        ordered = sorted(dirty)
        for pos in range(0, len(ordered), BATCH):
            keys = ordered[pos:pos + BATCH]
            params = {f"id{i}": key for i, key in enumerate(keys)}
            slots = ",".join(":" + name for name in params)
            prior = dict((await db.execute(text(
                "UPDATE archive_sync_log SET until_rev=:v WHERE until_rev IS NULL "
                f"AND email_id IN ({slots}) RETURNING email_id, structure_rev"
            ), dict(params, v=version))).tuples().all())
            after = await _project(db, keys)
            rows = [
                dict(k=key, v=version, t=now, p=after.get(key),
                     s=version if dirty[key] or key not in prior else prior[key])
                for key in keys if key in prior or key in after
            ]
            if rows:
                await db.execute(text(
                    "INSERT INTO archive_sync_log(email_id,since,structure_rev,recorded_at,payload) "
                    "VALUES(:k,:v,:s,:t,:p)"
                ), rows)
    return version, int(bool(rules))


async def lock_state(db, account):
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        connection = await db.connection()
        if not (await connection.get_raw_connection()).driver_connection.in_transaction:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = (await db.execute(text("SELECT * FROM archive_sync_state WHERE slot=1"))).one()
        path = (await db.execute(text("PRAGMA database_list"))).first()[2]
        stamp = Path(path).stat().st_ino if path else 0
    else:
        row = (await db.execute(text(
            "SELECT *, 'archive_sync_state'::regclass::oid AS stamp "
            "FROM archive_sync_state WHERE slot=1 FOR UPDATE"
        ))).one()
        stamp = row.stamp
    scope = f"archive/v1:{row.instance}:{stamp}:{owner_key()}:{account}"
    return row, hashlib.sha256(scope.encode()).hexdigest()


async def refresh(db, state):
    now = int(time.time())
    version, reset = await _flush(db, state.version, now)
    floor = state.floor
    pruned = state.pruned_at
    if pruned + 3600 <= now:
        pruned = now
        expired = await db.scalar(text(
            "SELECT max(since) FROM archive_sync_log WHERE recorded_at <= :t"
        ), {"t": now - RETENTION})
        if expired and expired > floor:
            floor = expired
            # Keep all current metadata. Old tombstones are unnecessary once
            # clients below the low-water mark must request a new snapshot.
            await db.execute(text(
                "DELETE FROM archive_sync_log WHERE until_rev <= :f OR (payload IS NULL AND since <= :f)"
            ), {"f": floor})
    rules = state.rules + reset
    if version != state.version or reset or pruned != state.pruned_at:
        await db.execute(text(
            "UPDATE archive_sync_state SET version=:v, floor=:f, rules=:r, pruned_at=:t WHERE slot=1"
        ), {"v": version, "f": floor, "r": rules, "t": pruned})
    return version, floor, rules


async def page(db, lower, upper, after, key, limit, snapshot):
    # The (since, email_id) keyset also handles many changed IDs in one commit.
    query = (
        "SELECT email_id, since, structure_rev, payload FROM archive_sync_log "
        "WHERE (since, email_id) > (:a,:i) AND since > :lo AND since <= :b AND (until_rev IS NULL OR until_rev > :b) "
        + ("AND payload IS NOT NULL " if snapshot else "")
        + "ORDER BY since, email_id LIMIT :count"
    )
    rows = (await db.execute(text(query), {
        "a": after, "i": key, "lo": lower, "b": upper, "count": limit + 1,
    })).all()
    changes = []
    size = 0
    for row in rows[:limit]:
        size += len((row.payload or "").encode()) + 80
        if size > 4 * 1024 * 1024:
            if not changes:
                raise OverflowError
            break
        if row.payload is None:
            changes.append(dict(op="remove", id=row.email_id))
        else:
            changes.append(dict(op="upsert", id=row.email_id, structural=row.structure_rev > lower,
                                **json.loads(row.payload)))
    last = rows[len(changes) - 1] if changes else None
    return changes, (last.since, last.email_id) if len(rows) > len(changes) else None
