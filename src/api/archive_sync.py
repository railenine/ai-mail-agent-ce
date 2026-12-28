"""Read-only, cookie-authenticated archive change feed and batched readers."""
import base64
import hmac
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import Field
from sqlalchemy import LargeBinary, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import panel_login, workspace
from src.api.compose import Input, require_owner_session
from src.api.workspace_reader import reader_account_context
from src.db import Email, get_db
from src.mail import archive_changes as changes
from src.mail import conditional_threads as grouping

router = APIRouter(prefix="/archive/sync", dependencies=[Depends(require_owner_session)])
MAX_DETAILS = 4 * 1024 * 1024


class ReadPage(Input):
    cursor: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=100, ge=1, le=500)


def sign(encoded):
    return panel_login.digest("archive.sync.cursor.v1\0" + encoded)


def issue(archive, rules, mode, lower, upper, after, key, expiry):
    data = json.dumps([archive, rules, mode, lower, upper, after, key, expiry], separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(data.encode()).decode().rstrip("=")
    return encoded + "." + sign(encoded)


def resume(token, archive, rules, version, floor, now):
    if token is None:
        return "snapshot", 0, version, 0, 0, now + changes.RETENTION
    if not token.isascii():
        return None
    data, _, mac = token.partition(".")
    if not hmac.compare_digest(sign(data), mac):
        return None
    # Only the authenticated, versioned server representation is decoded.
    identity, rule_epoch, mode, lower, upper, after, key, expires = json.loads(
        base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
    if identity != archive or now >= expires or rules != rule_epoch or upper > version:
        return None
    if mode == "checkpoint":
        if upper < floor:
            return None
        return "delta", upper, version, upper, 0, now + changes.RETENTION
    if (upper if mode == "snapshot" else lower) < floor:
        return None
    return mode, lower, upper, after, key, expires


@router.post("")
async def sync(request: ReadPage, db: AsyncSession = Depends(get_db)):
    account = reader_account_context()
    state, archive = await changes.lock_state(db, account)
    version, floor, rules = await changes.refresh(db, state)
    now = int(time.time())
    position = resume(request.cursor, archive, rules, version, floor, now)
    if position is None:
        # Keep low-water and rule-epoch advances even on an expired cursor.
        await db.commit()
        return JSONResponse({"detail": {"code": "cursor_expired"}}, status_code=410)
    mode, lower, upper, after, key, expires = position
    try:
        items, following = await changes.page(db, lower, upper, after, key, request.limit, mode == "snapshot")
    except OverflowError:
        raise HTTPException(413, detail="Archive metadata exceeds page limit") from None
    if following:
        token = issue(archive, rules, mode, lower, upper, *following, expires)
    else:
        token = issue(archive, rules, "checkpoint", upper, upper, upper, 0, now + changes.RETENTION)
    await db.commit()
    return JSONResponse(dict(mode=mode, archive=archive, account=account, changes=items,
                             more=bool(following), next_cursor=token))


class Branches(Input):
    path: str = Field(min_length=1, max_length=1024)
    ids: list[int] = Field(min_length=1, max_length=64)


@router.post("/threads")
async def read_branches(data: Branches, db: AsyncSession = Depends(get_db)):
    """Combine singleton threads from one physical folder. Never fetch live IMAP."""
    ids = data.ids
    if len(set(ids)) != len(ids) or not all(0 < key <= 2147483647 for key in ids):
        raise HTTPException(422, detail="Invalid archive ids")
    snapshot = await workspace.workspace_archive.for_read(db, allow_cold=True, require_committed=True)
    if snapshot is None or snapshot.index is None:
        raise HTTPException(503, detail="Archive index unavailable")
    index = snapshot.index
    folder = workspace.find_server_folder(index.folders, data.path)
    config = await grouping.setting(db, path=data.path)
    view = await grouping.physical_view(db, index, folder, config)
    conflict = HTTPException(409, detail={"code": "grouping_changed"})
    revisions = {}
    for key in ids:
        if key not in index.by_folder.get(data.path, {}):
            raise conflict
        if view:
            branch = view.by_id.get(key)
            if not branch or len(branch.ids) != 1 or grouping.branch_partial(index, folder, branch):
                raise conflict
            revisions[key] = grouping.branch_revision(index, folder, branch, config.revision)
        else:
            if len(index.groups[folder.by_cargo][key]) != 1 or index.incomplete(folder, key):
                raise conflict
            revisions[key] = index.revision(folder, key)
    # Bound the actual source bytes before materialising even HTML-only rows.
    # A separate check below also accounts for JSON escaping and metadata.
    def byte_length(column):
        length = (func.length(cast(column, LargeBinary)) if db.get_bind().dialect.name == "sqlite"
                  else func.octet_length(column))
        return func.coalesce(length, 0)

    size = await db.scalar(select(func.sum(
        byte_length(Email.body_text) + byte_length(Email.body_html)
    )).where(Email.id.in_(ids)))
    if size and size > MAX_DETAILS:
        raise HTTPException(413, detail="Reduce batch size")
    locations = {row.id: row for row in index.members(folder.path, ids)}
    result = await workspace.archived_messages(db, locations, aliases=index.aliases(ids),
                                               chronological=True, sent_dates=index.sent_dates, mirror=True)
    records = {row["archive_id"]: row for row in result}
    if records.keys() != set(ids):
        raise conflict
    items = []
    for key in ids:
        name = view.by_id[key].name if view else None
        items.append(workspace.RuleConversation(
            messages=[records[key]], partial=False, archive_revision=revisions[key],
            thread_subject=name or workspace.thread_subject([index.title_headers[key]]),
            page_order="newest" if name else None, message_count=1 if name else None,
        ).model_dump_json())
    body = ('{"items":[' + ",".join(items) + "]}").encode()
    if len(body) > MAX_DETAILS:
        raise HTTPException(413, detail="Reduce batch size")
    return Response(content=body, media_type="application/json")
