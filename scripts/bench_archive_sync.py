"""Synthetic ASGI benchmark for the Community archive cursor.

    python -IB scripts/bench_archive_sync.py [--sizes 10000 50000 100000] [--limit 500]

Each archive runs in its own process with a disposable SQLite database, real
panel login and no application lifespan. Only the versioned sync endpoint
is timed. Traffic counts JSON payload bytes in both directions. No sockets,
IMAP, local mailbox, user configuration, credentials or message files.
"""
import argparse
import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from time import perf_counter, process_time
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://benchmark.invalid"
ENDPOINT = "/api/workspace/archive/sync"
STAMP = datetime(2026, 1, 1, tzinfo=UTC)
BODY = "body-marker-do-not-transfer"
HOST_ENV = {"SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL"}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def memory():
    """Return resident bytes and process lifetime high-water mark."""
    if os.name == "nt":
        import ctypes as c
        from ctypes.wintypes import DWORD, HANDLE

        class Counters(c.Structure):
            _fields_ = [("cb", DWORD), ("PageFaultCount", DWORD), ("PeakWorkingSetSize", c.c_size_t),
                        ("WorkingSetSize", c.c_size_t), ("unused", c.c_size_t * 6)]

        counter = Counters()
        counter.cb = c.sizeof(counter)
        process = c.windll.kernel32.GetCurrentProcess
        process.restype = HANDLE
        query = c.windll.psapi.GetProcessMemoryInfo
        query.argtypes = [HANDLE, c.POINTER(Counters), DWORD]
        require(query(process(), c.byref(counter), counter.cb), "Cannot measure working set")
        return counter.WorkingSetSize, counter.PeakWorkingSetSize
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform.startswith("linux"):
        pages = int(Path("/proc/self/statm").read_text().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE"), peak * 1024
    return None, peak if sys.platform == "darwin" else peak * 1024


def row(i):
    return dict(id=i, message_id=f"<archive-{i}@example.test>", subject=f"Поставка {i}",
                sender=f"vendor-{i % 80}@example.test", recipients=["receiver@example.test"],
                body_text=BODY + "x" * 256, received_at=STAMP + timedelta(seconds=i),
                raw_archive_path=f"{i}.eml", is_read=i % 3 != 0,
                attachments_metadata=[] if i % 10 else [
                    dict(filename=f"offer-{i}.pdf", is_attachment=True, download_part_id=0,
                         content_type="application/pdf", size=1024 * 1024)])


def folders(i):
    if i % 20 == 0:
        return ["INBOX", "Filed"]
    return ["INBOX" if i % 2 else "Filed"]


async def seed(engine, size):
    from src.db import ArchivedFolderMembership as Link, Email
    async with engine.begin() as conn:
        for start in range(1, size + 1, 500):
            ids = range(start, min(start + 500, size + 1))
            await conn.execute(Email.__table__.insert(), [row(i) for i in ids])
            await conn.execute(Link.__table__.insert(), [
                dict(email_id=i, folder=f, is_read=i % 3 != 0) for i in ids for f in folders(i)
            ])


async def offline_changes(engine, size):
    from sqlalchemy import delete, insert, update
    from src.db import ArchivedFolderMembership as Link, Email
    async with engine.begin() as conn:
        await conn.execute(insert(Email).values(**row(size + 1)))
        await conn.execute(insert(Link).values(email_id=size + 1, folder="INBOX"))
        await conn.execute(update(Email).where(Email.id == 2).values(is_important=True))
        await conn.execute(delete(Link).where(Link.email_id == 3))
        await conn.execute(insert(Link).values(email_id=3, folder="Filed"))
        await conn.execute(update(Email).where(Email.id == 4).values(archive_trashed_at=STAMP))


async def measure(client, size, limit, sql, index_times):
    cursor = archive = account = None
    phases = {}

    async def sync(name, expected):
        nonlocal archive, account, cursor
        snapshot = cursor is None
        seen = bytearray(size + 2)
        requests = sent = received = upserts = removes = 0
        start_sql = len(sql)
        index_times.clear()
        wall, cpu = perf_counter(), process_time()
        while True:
            requests += 1
            require(requests <= size + 2, "Unbounded pagination")
            r = await client.post(ENDPOINT, json={"cursor": cursor, "limit": limit})
            if requests == 1:
                first_page = perf_counter() - wall
                first_sql = len(sql) - start_sql
            require(r.status_code == 200, f"{name} returned HTTP {r.status_code}")
            require("no-store" in r.headers.get("cache-control", ""), "Missing cache restriction")
            require(BODY.encode() not in r.content, "Body sent in metadata stream")
            sent += len(r.request.content)
            received += len(r.content)
            page = r.json()
            if archive is None:
                archive = page["archive"]
                account = page["account"]
            require(archive and page["archive"] == archive, "Archive identity changed")
            require(account and page["account"] == account, "Account changed")
            require(page["mode"] == ("snapshot" if snapshot else "delta"), "Unexpected mode")
            changes = page["changes"]
            require(len(changes) <= limit, "Oversized sync page")
            for item in changes:
                key = item["id"]
                require(0 < key <= size + 1 and not seen[key], "Duplicate or invalid ID")
                seen[key] = 1
                op = item["op"]
                if snapshot:
                    require(key <= size and op == "upsert", "Unexpected snapshot row")
                    require(set(item["folders"]) == set(folders(key)), "Missing folder membership")
                    require(item["has_attachments"] == (key % 10 == 0), "Attachment indicator mismatch")
                else:
                    require(expected.get(key) == op, "Unexpected delta")
                    if key == 2:
                        require(item["is_important"] and not item["structural"], "Incorrect mark update")
                    elif key == 3:
                        require(item["folders"] == ["Filed"], "Incorrect move destination")
                upserts += op == "upsert"
                removes += op == "remove"
            after = page["next_cursor"]
            require(isinstance(after, str) and after, "Missing cursor")
            require(type(page["more"]) is bool, "Invalid page delimiter")
            if page["more"]:
                require(after != cursor, "Stalled cursor")
            cursor = after
            if not page["more"]:
                break
        elapsed, cpu_time = perf_counter() - wall, process_time() - cpu
        require(sum(seen) == (size if snapshot else len(expected)), "Incomplete sync response")
        require(len(index_times) == requests, "Missing index timings")
        rss, peak = memory()
        phases[name] = dict(requests=requests, request_bytes=sent, response_bytes=received,
                            first_index_ms=round(index_times[0] * 1000, 2),
                            first_page_ms=round(first_page * 1000, 2), first_page_sql=first_sql,
                            upserts=upserts, removes=removes, sql_statements=len(sql) - start_sql,
                            elapsed_ms=round(elapsed * 1000, 2), cpu_ms=round(cpu_time * 1000, 2),
                            rss_bytes=rss, peak_rss_bytes=peak)

    from sqlalchemy import update
    from src.db import Email, engine
    await sync("snapshot", {})
    await sync("unchanged", {})
    await offline_changes(engine, size)
    await sync("after_offline", {size + 1: "upsert", 2: "upsert", 3: "upsert", 4: "remove"})
    async with engine.begin() as conn:
        await conn.execute(update(Email).where(Email.id == 4).values(archive_trashed_at=None))
    await sync("restored", {4: "upsert"})
    await sync("unchanged_again", {})
    return phases


async def isolated_run(directory, size, limit):
    database = directory / "synthetic.db"

    def guard(event, args):
        if event == "sqlite3.connect":
            require(Path(args[0]).resolve() == database, "Refusing external database")
        if event == "open" and isinstance(args[0], (str, bytes)):
            path = Path(os.fsdecode(args[0]))
            require(path.name.lower() != ".env" and path.suffix.lower() != ".eml", "Refusing mailbox files")
            if path != Path(os.devnull) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                require(path.resolve().is_relative_to(directory), "Refusing external writes")
        if event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"}:
            raise RuntimeError("External network is disabled")

    sys.addaudithook(guard)
    password = secrets.token_urlsafe(27)
    os.environ.update(APP_AUTH_ENABLED="true", APP_AUTH_USERNAME="benchmark", APP_AUTH_PASSWORD=password,
                      IMAP_ENABLED="false", MAIL_SYNC_ON_START="false", MAIL_STORAGE_PATH=str(directory / "mail"),
                      DATABASE_USE_POSTGRES="false", DATABASE_URL="sqlite+aiosqlite:///" + database.as_posix())
    logging.disable(logging.INFO)
    sys.path.insert(0, str(ROOT))
    import httpx
    from fastapi import FastAPI
    from sqlalchemy import event
    from src.api.panel_login import COOKIE
    from src.api.router import api_router
    from src.api.security import protect_panel
    from src.db import engine, init_db
    from src.mail import archive_changes

    require(engine.dialect.name == "sqlite" and Path(engine.url.database).resolve() == database,
            "Unexpected database engine")
    app = FastAPI()
    app.middleware("http")(protect_panel)
    app.include_router(api_router)
    try:
        await init_db()
        await seed(engine, size)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False,
                                     headers={"Origin": ORIGIN, "X-Community-Client": "aima"}) as client:
            response = await client.post("/login", data=dict(username="benchmark", password=password, next="/"))
            require(response.status_code == 303 and COOKIE in client.cookies, "Sign-in failed")
            sql = bytearray()
            event.listen(engine.sync_engine, "before_cursor_execute", lambda *args: sql.append(1))
            rss, peak = memory()
            index_times = []
            refresh = archive_changes.refresh

            async def timed_refresh(*args, **kwargs):
                start = perf_counter()
                result = await refresh(*args, **kwargs)
                index_times.append(perf_counter() - start)
                return result

            with patch.object(archive_changes, "refresh", timed_refresh):
                phases = await measure(client, size, limit, sql, index_times)
            return dict(size=size, limit=limit, baseline_rss_bytes=rss, baseline_peak_rss_bytes=peak, phases=phases)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[10_000, 50_000, 100_000])
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(sys.flags.isolated and sys.flags.dont_write_bytecode, "Run with python -IB")
    require(1 <= args.limit <= 500 and all(16 <= n <= 100_000 for n in args.sizes), "Invalid size or limit")
    if args.worker:
        require(len(args.sizes) == 1, "One process per size")
        for key in list(os.environ):
            if key.upper() not in HOST_ENV:
                del os.environ[key]
        start = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            os.chdir(directory)
            try:
                result = asyncio.run(isolated_run(directory, args.sizes[0], args.limit))
            finally:
                os.chdir(start)
        print(json.dumps(result, sort_keys=True), flush=True)
        return
    for size in args.sizes:
        subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()), "--worker",
                        "--sizes", str(size), "--limit", str(args.limit)], check=True,
                       env={k: v for k, v in os.environ.items() if k.upper() in HOST_ENV})


if __name__ == "__main__":
    main()
