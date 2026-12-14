"""Short-lived, single-use confirmations for the single-account mail workspace."""

import asyncio
import hmac
import os
import secrets
import sqlite3
import stat
import time
from contextlib import asynccontextmanager, closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.mail.imap_move import IMAPMoveError
from src.mail.archive import archive_folder_lock
from src.config import settings


MAX_SELECTION = 50
MAX_PREVIEW_ROWS = 500
PREVIEW_TTL = 300
MAX_PLANS = 128
MAX_UNRESOLVED = 512
CONFIRM_SECONDS = 60
OpaqueID = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32}$", min_length=32, max_length=32)]


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    preview_id: OpaqueID
    selected_row_ids: list[OpaqueID] = Field(min_length=1, max_length=MAX_SELECTION)
    include_sent: bool = False


@dataclass
class MovePlan:
    account_key: str
    journal_account: str
    destination_folder: str
    destination_uidvalidity: int
    rows: dict[str, dict]
    deadline: float
    generation: int


def source_location(row):
    folder = row["folder"]
    return ("INBOX" if folder.upper() == "INBOX" else folder, row["uid_validity"], row["uid"])


def prepare_store(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        return  # Windows uses the storage directory's inherited ACL.
    for path, directory in ((root, True), (root / "admission.sqlite3", False), (root / "journal.sqlite3", False)):
        mode = 0o700 if directory else 0o600
        flags = os.O_DIRECTORY if directory else os.O_CREAT | os.O_RDWR | os.O_NONBLOCK
        fd = os.open(path, flags | os.O_NOFOLLOW, mode)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
                raise PermissionError("Unexpected move-control owner or file type")
            permissions = stat.S_IMODE(info.st_mode)
            if permissions & mode != mode:
                raise PermissionError("Insufficient move-control owner permissions")
            if permissions != mode:
                os.fchmod(fd, mode)  # Only remove permissions. Never override a restrictive owner mode.
        finally:
            os.close(fd)


def unresolved_pairs(journal, account):
    return set(journal.execute("SELECT validity, uid FROM unresolved WHERE account=?", (account,)))


@asynccontextmanager
async def archive_move_slot():
    # A full initial import may take several minutes. Let the caller try
    # again after the scan rather than sending a delayed mutation unobserved.
    try:
        await asyncio.wait_for(archive_folder_lock.acquire(), timeout=12)
    except TimeoutError as exc:
        raise HTTPException(409, detail={"code": "move_busy"}) from exc
    try:
        yield
    finally:
        archive_folder_lock.release()


@contextmanager
def operation_slot():
    """SQLite releases the admission lock on disconnect, including a worker crash."""
    try:
        root = Path(settings.mail_storage_path) / ".move-control"
        prepare_store(root)
        with closing(sqlite3.connect(root / "admission.sqlite3", timeout=0)) as gate:
            try:
                gate.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise HTTPException(409, detail={"code": "move_busy"}) from exc
                raise
            with closing(sqlite3.connect(root / "journal.sqlite3", isolation_level=None, timeout=0)) as journal:
                journal.execute("""CREATE TABLE IF NOT EXISTS unresolved (
                    account TEXT, folder TEXT, validity INTEGER, uid INTEGER,
                    PRIMARY KEY(account, folder, validity, uid))""")
                journal.execute("""CREATE TABLE IF NOT EXISTS generation (
                    id INTEGER PRIMARY KEY CHECK (id=1), value INTEGER NOT NULL)""")
                journal.execute("INSERT OR IGNORE INTO generation VALUES(1, 0)")
                yield journal, journal.execute("SELECT value FROM generation WHERE id=1").fetchone()[0]
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, detail={"code": "move_store_unavailable"}) from exc


class PreviewStore:
    """Opaque plans are worker-local; admission and uncertain sources survive across workers."""

    def __init__(self):
        self.plans: dict[str, MovePlan] = {}

    def reserve_preview(self, generation):
        now = time.monotonic()
        self.plans = {key: plan for key, plan in self.plans.items()
                      if plan.deadline > now and plan.generation == generation}
        if len(self.plans) >= MAX_PLANS:
            raise HTTPException(429, detail={"code": "preview_capacity"})

    def issue(self, data, account_key, journal_account, destination_folder, journal, generation):
        if len(data["rows"]) > MAX_PREVIEW_ROWS:
            raise HTTPException(409, detail={"code": "preview_too_large"})
        blocked = unresolved_pairs(journal, journal_account)
        rows = {}
        for row in data["rows"]:
            if (row["uid_validity"], row["uid"]) in blocked:
                row = dict(row, state="protected")
            rows[secrets.token_urlsafe(24)] = row
        public_rows = [
            {"row_id": row_id, **{key: row[key] for key in ("folder", "subject", "sender", "date", "state")}}
            for row_id, row in rows.items()
        ]
        preview_id = secrets.token_urlsafe(24)
        self.plans[preview_id] = MovePlan(
            account_key, journal_account, destination_folder, data["destination_uidvalidity"], rows,
            time.monotonic() + PREVIEW_TTL,
            generation,
        )
        return {
            "preview_id": preview_id, "expires_at": datetime.now(UTC) + timedelta(seconds=PREVIEW_TTL),
            "destination_folder": destination_folder, "complete": data["complete"], "rows": public_rows,
        }

    def consume(self, request: ConfirmRequest, account_key: str, journal, generation):
        plan = self.plans.pop(request.preview_id, None)
        if plan is None or plan.deadline <= time.monotonic() or plan.generation != generation:
            raise HTTPException(409, detail={"code": "preview_expired"})
        if not hmac.compare_digest(plan.account_key, account_key):
            raise HTTPException(409, detail={"code": "account_changed"})
        selected = request.selected_row_ids
        allowed = {"eligible", "sent_opt_in"} if request.include_sent else {"eligible"}
        if len(selected) != len(set(selected)) or any(
            key not in plan.rows or plan.rows[key]["state"] not in allowed for key in selected
        ):
            raise HTTPException(422, detail={"code": "invalid_selection"})
        if journal.execute("SELECT count(*) FROM unresolved").fetchone()[0] >= MAX_UNRESOLVED:
            raise HTTPException(409, detail={"code": "reconciliation_required"})
        touched = {source_location(plan.rows[key]) for key in selected}
        if len(touched) != len(selected):
            raise HTTPException(422, detail={"code": "invalid_selection"})
        blocked = unresolved_pairs(journal, plan.journal_account)
        if any((validity, uid) in blocked for _, validity, uid in touched):
            raise HTTPException(409, detail={"code": "reconciliation_required"})
        # A generation change expires other workers' plans. Locally retain only disjoint ones.
        new_generation = generation + 1
        journal.execute("UPDATE generation SET value=? WHERE id=1", (new_generation,))
        for key, other in list(self.plans.items()):
            if other.generation != generation or (
                other.account_key == account_key and any(source_location(r) in touched for r in other.rows.values())
            ):
                del self.plans[key]
            else:
                other.generation = new_generation
        return plan


store = PreviewStore()


async def execute_selection(client, plan: MovePlan, selected: list[str], journal, deadline: float, *,
                            confirmed_locations=None, failure_codes=None):
    results = [{"row_id": key, "status": "not_attempted"} for key in selected]
    for result in results:
        if asyncio.get_running_loop().time() >= deadline:
            break
        row = plan.rows[result["row_id"]]
        identity = (plan.journal_account, *source_location(row))
        # Commit before issuing MOVE. Cancellation or process death leaves the exact source blocked.
        try:
            claimed = journal.execute("""
                INSERT INTO unresolved SELECT ?, ?, ?, ?
                WHERE NOT EXISTS (SELECT 1 FROM unresolved WHERE account=? AND validity=? AND uid=?)
            """, (*identity, plan.journal_account, row["uid_validity"], row["uid"]))
        except sqlite3.Error:
            # A reservation that cannot be durably recorded may never reach IMAP.
            break
        if not claimed.rowcount:
            break
        release = "DELETE FROM unresolved WHERE account=? AND folder=? AND validity=? AND uid=?"
        if asyncio.get_running_loop().time() >= deadline:
            journal.execute(release, identity)
            break
        try:
            async with asyncio.timeout_at(deadline):
                location = await client.move_message(
                    source_folder=row["folder"], source_uidvalidity=row["uid_validity"], uid=row["uid"],
                    destination_folder=plan.destination_folder,
                    expected_destination_uidvalidity=plan.destination_uidvalidity,
                    include_sent=row["state"] == "sent_opt_in",
                )
        except IMAPMoveError as exc:
            result["status"] = "unknown" if exc.code == "move_uncertain" else "not_moved"
            if failure_codes is not None:
                failure_codes[result["row_id"]] = exc.code
        except Exception:
            # If an unexpected transport error escapes the adapter, never infer no write.
            result["status"] = "unknown"
        else:
            result["status"] = "moved"
            if confirmed_locations is not None:
                confirmed_locations[result["row_id"]] = location
        if result["status"] != "unknown":
            try:
                journal.execute(release, identity)
            except sqlite3.Error:
                # Preserve the confirmed outcome and stop; never proceed with an unhealthy journal.
                break
        if result["status"] != "moved":
            break
    return {"results": results}
