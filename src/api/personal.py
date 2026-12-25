"""Only an authenticated owner can manage personal text. Never modify or annotate email payloads."""
from asyncio import to_thread
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field, model_validator
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.compose import Input, require_owner_session
from src.api.workspace import MoveRoute
from src.db import ArchivedFolderMembership, Email, EmailMailbox, get_db
from src.mail import personal_store as store
from src.mail.archive_workspace import workspace_archive
from src.mail.message_marks import batches
from src.mail.owner_work_profile import single_line

router = APIRouter(prefix="/personal", route_class=MoveRoute, dependencies=[Depends(require_owner_session)])
Number = Annotated[int, Field(gt=0, le=2_147_483_647)]
UID = Annotated[int, Field(gt=0, le=4_294_967_295)]
Key = Annotated[str, Field(pattern="^[0-9a-f]{32}$")]


class Change(Input):
    id: Key | None = None
    version: Number | None = None
    kind: Literal["note", "title", "draft"]
    scope: Literal["message", "thread"]
    ids: list[Number] = Field(min_length=1, max_length=4096)
    text: str = Field(max_length=16_000, repr=False)
    pinned: bool = False
    edit_id: Key | None = None
    edit_version: Number | None = None

    @model_validator(mode="after")
    def check_fields(self):
        if (self.id is None) != (self.version is None):
            raise ValueError("Incomplete revision")
        if len(set(self.ids)) != len(self.ids) or self.scope == "message" and len(self.ids) != 1:
            raise ValueError("Invalid target")
        if (self.edit_id is None) != (self.edit_version is None) or self.edit_id and self.kind != "draft":
            raise ValueError("Invalid draft reference")
        if "\x00" in self.text or self.kind != "draft" and not self.text.strip():
            raise ValueError("Invalid text")
        if self.kind == "title":
            if self.scope != "thread" or len(self.text) > 160:
                raise ValueError("Invalid title")
            self.text = single_line(self.text.strip())
        return self


class Location(Input):
    folder: str = Field(min_length=1, max_length=1024)
    uid_validity: UID
    uid: UID


class Resolve(Input):
    keys: list[Location] = Field(max_length=1000)


def conflict():
    return HTTPException(409, detail={"code": "personal_conflict"})


async def private_io(operation, *args):
    try:
        return await to_thread(operation, *args)
    except store.Conflict:
        raise conflict() from None
    except (OSError, sqlite3.Error):
        raise HTTPException(503, detail={"code": "personal_unavailable"}) from None


def _current(snapshot, path, epoch):
    if not snapshot:
        return True
    marker = snapshot.coverage.get(path)
    return bool(marker and marker.validity == epoch)


@router.post("/resolve")
async def resolve(request: Resolve, db: AsyncSession = Depends(get_db)):
    keys = [(k.folder, k.uid_validity, k.uid) for k in request.keys]
    links = {}
    snapshot = workspace_archive.verified_catalog(db)
    location = EmailMailbox
    fields = (location.folder, location.uid_validity, location.uid)
    for batch in batches(set(keys)):
        result = await db.execute(select(*fields, location.email_id).join(Email).where(
            tuple_(*fields).in_(batch), Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None)))
        for folder, epoch, uid, email_id in result:
            if _current(snapshot, folder, epoch):
                links[folder, epoch, uid] = email_id
    return {"ids": [links.get(key) for key in keys]}


async def originals(db, ids, *, writing=False):
    # A folder move can assign a different UID. Only the original and the
    # permanent archive ID, never a subject, sender or IMAP path, identify it.
    result = {}
    for batch in batches(ids):
        query = select(Email.id, Email.message_id, Email.subject, Email.raw_archive_path).where(
            Email.id.in_(batch), Email.archive_trashed_at.is_(None), Email.raw_archive_path.is_not(None))
        if writing:
            query = query.with_for_update(read=True)
        for uid, message_id, subject, path in await db.execute(query):
            signature = sha256(json.dumps([message_id, Path(path).name]).encode()).hexdigest()
            result[uid] = (signature, subject or "")
    return result


def surviving(entry, sources):
    return [uid for uid, fingerprint in entry["anchors"].items()
            if uid in sources and fingerprint == sources[uid][0]]


async def visible(db, entries, sources):
    result = []
    by_id = {}
    for entry in entries:
        ids = surviving(entry, sources)
        if not ids:
            continue
        item = {key: value for key, value in entry.items() if key != "anchors"}
        item.update(ids=ids, subject=sources[ids[0]][1], folders=set(), live_keys=[])
        result.append(item)
        for uid in ids:
            by_id.setdefault(uid, []).append(item)
    snapshot = workspace_archive.verified_catalog(db)
    member = ArchivedFolderMembership
    location = EmailMailbox
    for batch in batches(by_id):
        for uid, path in await db.execute(select(member.email_id, member.folder).where(member.email_id.in_(batch))):
            for item in by_id[uid]:
                item["folders"].add(path)
        keys = select(location.email_id, location.folder, location.uid_validity, location.uid).where(
            location.email_id.in_(batch)).order_by(location.email_id, location.folder, location.uid)
        for uid, folder, epoch, live in await db.execute(keys):
            if _current(snapshot, folder, epoch):
                for item in by_id[uid]:
                    item["live_keys"].append(dict(id=uid, folder=folder, uid_validity=epoch, uid=live))
    for item in result:
        item["folders"] = sorted(item["folders"])
    return result


@router.get("")
async def list_personal(db: AsyncSession = Depends(get_db)):
    entries = await private_io(store.read)
    sources = await originals(db, {uid for entry in entries for uid in entry["anchors"]})
    items = await visible(db, entries, sources)
    # Include membership changes even when nobody edited a note.
    state = [(i["id"], i["version"], i["ids"], i["folders"], i["live_keys"]) for i in items]
    return {"items": items, "revision": sha256(json.dumps(state).encode()).hexdigest()}


@router.post("")
async def change_personal(change: Change, db: AsyncSession = Depends(get_db)):
    prior = await private_io(store.read, change.id) if change.id else []
    ids = set(change.ids)
    if change.id:
        if not prior or prior[0]["version"] != change.version:
            raise conflict()
        ids.update(prior[0]["anchors"])
    sources = await originals(db, ids, writing=True)
    if not set(change.ids).issubset(sources):
        raise conflict()
    anchors = {uid: sources[uid][0] for uid in change.ids}
    if prior:
        original = prior[0]
        active = surviving(original, sources)
        if not active or change.scope == "message" and active != change.ids:
            raise conflict()
        # Explicit reattachment is possible for a split thread, but never
        # through reuse of an old ID for a different original.
        if set(change.ids) & (set(original["anchors"]) - set(active)):
            raise conflict()
        if "pinned" not in change.model_fields_set:
            change.pinned = original["pinned"]
        # Editing or pinning a partially trashed thread must not silently drop
        # its temporarily hidden memberships. Only an explicit new set replaces them.
        if change.ids == active:
            anchors = original["anchors"]
    saved = await private_io(store.save, change, anchors)
    return (await visible(db, [saved], sources))[0]


@router.delete("/{key}")
async def delete_personal(key: Key, version: int = Query(gt=0, le=2_147_483_647)):
    await private_io(store.delete, key, version)
    return {"ok": True}
