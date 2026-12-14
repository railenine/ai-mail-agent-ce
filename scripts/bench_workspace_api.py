"""Offline workspace P0: real FastAPI/IMAP client/SQLite, synthetic IMAP wire.

Run with ``python -I scripts/bench_workspace_api.py --help``. No lifespan,
external sockets, provider configuration, mailbox credentials or repository data.
"""

import argparse
import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from functools import wraps
from itertools import product
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BASE = "/api/workspace/folders"
HOST = "benchmark.invalid"
USER = "benchmark"
PASSWORD = "benchmark-only"
EPOCHS = {"INBOX": 101, "Filed": 102}
CAPABILITIES = b"* CAPABILITY IMAP4rev1 SORT MOVE UIDPLUS SPECIAL-USE\r\n"
ROOT_ID = b"<opening@fixture.invalid>"
FETCH = re.compile(
    rb"(UID )?FETCH ([0-9:,]+) \(UID FLAGS INTERNALDATE "
    rb"(?:BODY\.PEEK\[HEADER\.FIELDS \(([A-Z -]+)\)\]|RFC822\.SIZE BODY\.PEEK\[\])<0\.(\d+)>\)"
)
SEARCH = re.compile(rb'(?:HEADER ([A-Za-z-]+)|(FROM|SUBJECT)) "([^"\\]+)"')


class BenchmarkError(RuntimeError):
    """Only static messages or numeric status codes, never request data."""


def require(test, reason):
    if not test:
        raise BenchmarkError(reason)


@dataclass
class Trace:
    start: float = field(default_factory=perf_counter)
    calls: Counter = field(default_factory=Counter)
    times: dict = field(default_factory=lambda: defaultdict(float))
    wire_bytes: int = 0

    def add(self, name, start):
        self.calls[name] += 1
        self.times[name] += (perf_counter() - start) * 1000


@dataclass(frozen=True)
class Message:
    date: datetime
    fields: dict
    text: str

    def header(self, fields):
        return b"".join(key + b": " + self.fields[key] + b"\r\n"
                        for key in fields if key in self.fields) + b"\r\n"

    def body(self):
        return self.header(self.fields) + self.text.encode("ascii") + b"\r\n"


def fixture(size, length):
    date = datetime(2026, 1, 1, tzinfo=UTC)

    def message(key, seconds, subject, *, reply=False):
        stamp = date + timedelta(seconds=seconds)
        fields = {
            b"MESSAGE-ID": b"<" + key + b"@fixture.invalid>",
            b"SUBJECT": subject,
            b"FROM": b"sender@fixture.invalid",
            b"TO": b"reader@fixture.invalid",
            b"DATE": format_datetime(stamp).encode(),
        }
        if reply:
            fields |= {b"REFERENCES": ROOT_ID, b"IN-REPLY-TO": ROOT_ID}
        return Message(stamp, fields, f"Synthetic readable text: {key.decode('ascii')}.")

    def filler(count, prefix):
        return {
            uid: message(prefix + str(uid).encode(), uid, prefix + b" " + str(uid).encode())
            for uid in range(1, count + 1)
        }

    inbox = filler(size - 1, b"inbox")
    filed = filler(size // 4, b"filed")
    for index in range(length - 1):
        key = b"opening" if not index else f"reply-{index}".encode()
        filed[len(filed) + 1] = message(key, -length + index, b"Selected topic", reply=bool(index))
    inbox[size] = message(b"latest", size, b"Re: Selected topic", reply=length > 1)
    return {"INBOX": inbox, "Filed": filed}


def card_position(card):
    return card["folder"], card["uid"]


def verify_location(card, position, stage):
    folder, uid = position
    location = {"folder": folder, "uid": uid, "uid_validity": EPOCHS[folder]}
    require(card_position(card) == position and location in card["mailbox_locations"],
            f"{stage} returned unexpected fixture location")


def verify_body(card, position, boxes, stage):
    verify_location(card, position, stage)
    folder, uid = position
    require(card["body_text"].strip() == boxes[folder][uid].text,
            f"{stage} returned unexpected fixture text")


def numbers(kind, uids):
    return b"* " + kind + b" " + b" ".join(str(uid).encode() for uid in uids) + b"\r\n"


class Wire:
    """Small read-only IMAP peer; responses still go through _FolderProtocol."""

    def __init__(self, protocol, boxes, delay, trace):
        self.protocol = protocol
        self.boxes = boxes
        self.delay = delay
        self.trace = trace
        self.selected = None
        self.pending = set()
        self.closed = False

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True
            for handle in self.pending:
                handle.cancel()
            self.pending.clear()
            self.protocol.connection_lost(None)

    abort = close

    def deliver(self, name, payload, started):
        def receive():
            self.pending.remove(handle)
            self.trace.add(name, started)
            self.trace.wire_bytes += len(payload)
            self.protocol.data_received(payload)

        handle = self.protocol.loop.call_later(self.delay, receive)
        self.pending.add(handle)

    def write(self, line):
        started = perf_counter()
        tag, command = line.removesuffix(b"\r\n").split(b" ", 1)
        name, payload = self.respond(command)
        self.deliver(name, payload + tag + b" OK done\r\n", started)

    def respond(self, command):
        if command == b"CAPABILITY":
            return "capability", CAPABILITIES
        if command == f'LOGIN {USER} "{PASSWORD}"'.encode():
            return "login", b""
        if command in (b'LIST "" "*"', b'LIST "" "*" RETURN (SPECIAL-USE)'):
            return "list", b"".join(f'* LIST (\\HasNoChildren) "/" "{path}"\r\n'.encode() for path in self.boxes)
        if command == b"LOGOUT":
            return "logout", b"* BYE closed\r\n"
        if command.startswith(b"EXAMINE "):
            path = command.removeprefix(b"EXAMINE ").strip(b'"').decode()
            require(path in self.boxes, "unexpected EXAMINE")
            self.selected = path
            return "examine", (
                f"* {len(self.boxes[path])} EXISTS\r\n"
                f"* OK [UIDVALIDITY {EPOCHS[path]}] epoch\r\n* OK [READ-ONLY] examined\r\n".encode()
            )
        require(self.selected is not None, "command needs a selected fixture folder")
        rows = self.boxes[self.selected]
        if command == b"UID SORT (ARRIVAL) US-ASCII ALL":
            return "sort", numbers(b"SORT", sorted(rows, key=lambda uid: (rows[uid].date, uid)))
        if command == b"UID SEARCH ALL":
            return "membership_search", numbers(b"SEARCH", rows)
        if command.startswith(b"UID SEARCH "):
            criteria = command.removeprefix(b"UID SEARCH ")
            terms = list(SEARCH.finditer(criteria))
            expected = b"OR " * (len(terms) - 1) + b" ".join(term[0] for term in terms)
            require(bool(terms) and expected == criteria, "unsupported synthetic SEARCH")
            matches = [((term[1] or term[2]).upper(), term[3].lower()) for term in terms]
            return "candidate_search", numbers(b"SEARCH", [
                uid for uid, msg in rows.items()
                if any(value in msg.fields.get(key, b"").lower() for key, value in matches)
            ])
        structure = re.fullmatch(rb"UID FETCH ([0-9,]+) \(UID RFC822\.SIZE BODYSTRUCTURE\)", command)
        if structure:
            return "structure", b"".join(
                f"* {uid} FETCH (UID {uid} RFC822.SIZE {len(rows[uid].body())} ".encode()
                + b'BODYSTRUCTURE ("TEXT" "PLAIN" NIL NIL NIL "7BIT" 50 2))\r\n'
                for uid in map(int, structure[1].split(b","))
            )
        match = FETCH.fullmatch(command)
        require(match is not None, "unsupported or non-read-only synthetic IMAP command")
        uid_mode, uidset, header_fields, limit = match.groups()
        if b":" in uidset:
            first, last = map(int, uidset.split(b":"))
            uids = range(first, last + 1)
        else:
            uids = sorted(map(int, uidset.split(b",")))
        require(header_fields or (uid_mode and len(uids) == 1), "expected a single exact body PEEK")
        payload = []
        for uid in uids:  # Dense UIDs == sequences in this fixture.
            msg = rows[uid]
            if header_fields:
                body = msg.header(header_fields.split())
                section = b"BODY[HEADER.FIELDS (" + header_fields + b")]<0>"
                size = b""
            else:
                body = msg.body()
                section = b"BODY[]<0>"
                size = f"RFC822.SIZE {len(body)} ".encode()
            body = body[:int(limit)]
            # Fixture crosses New Year; avoid locale-dependent month names.
            month = "Jan" if msg.date.month == 1 else "Dec"
            date = f"{msg.date:%d}-{month}-{msg.date:%Y %H:%M:%S} +0000"
            payload.append(
                f'* {uid} FETCH (UID {uid} FLAGS () INTERNALDATE "{date}" '.encode() + size
                + section + f" {{{len(body)}}}\r\n".encode() + body + b")\r\n"
            )
        return "headers" if header_fields else "peek", b"".join(payload)


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": round(ordered[math.ceil(p * len(ordered) / 100) - 1], 3) for p in (50, 95)}


def summarize(samples):
    phases = set().union(*(trace.calls for trace, *_ in samples))
    return {
        "requests": len(samples),
        "elapsed_ms": percentiles([elapsed for _, elapsed, _ in samples]),
        "http_body_bytes": percentiles([size for _, _, size in samples]),
        "imap_response_bytes": percentiles([trace.wire_bytes for trace, _, _ in samples]),
        "phases": {
            phase: {
                "calls_per_request": [
                    min(trace.calls[phase] for trace, _, _ in samples),
                    max(trace.calls[phase] for trace, _, _ in samples),
                ],
                "total_ms_per_request": percentiles([trace.times[phase] for trace, _, _ in samples]),
            }
            for phase in sorted(phases)
        },
    }


async def seed_db(engine, boxes, db, sqlalchemy):
    async with engine.begin() as connection:
        await connection.execute(sqlalchemy.delete(db.EmailMailbox))
        await connection.execute(sqlalchemy.delete(db.Email))
        email_id = 0
        for path, box in boxes.items():
            emails, locations = [], []
            for uid, message in box.items():
                email_id += 1
                emails.append({
                    "id": email_id, "message_id": message.fields[b"MESSAGE-ID"].decode(),
                    "sender": message.fields[b"FROM"].decode(), "received_at": message.date,
                })
                locations.append({
                    "email_id": email_id, "folder": path, "uid": uid, "uid_validity": EPOCHS[path],
                    "last_seen_at": message.date,
                })
                if len(emails) == 500 or uid == len(box):
                    await connection.execute(sqlalchemy.insert(db.Email.__table__), emails)
                    await connection.execute(sqlalchemy.insert(db.EmailMailbox.__table__), locations)
                    emails.clear()
                    locations.clear()


async def benchmark(args):
    import httpx
    import sqlalchemy
    from src import db
    from src.api import workspace
    from src.main import app
    from src.mail import imap_client

    active = None
    boxes = {}
    delay = 0.0

    def create_client(client, host, port, loop, conn_lost_cb, ssl_context):
        require((host, port) == (HOST, 993) and ssl_context is not None and active is not None,
                "refusing unexpected IMAP session")
        loop = loop or asyncio.get_running_loop()
        client.protocol = imap_client._FolderProtocol(loop, conn_lost_cb)
        wire = Wire(client.protocol, boxes, delay, active)

        async def connect():
            client.protocol.connection_made(wire)
            wire.deliver("greeting", b"* OK synthetic IMAP ready\r\n", perf_counter())

        client.connection_task = loop.create_task(connect())

    def timed(function, name):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            started = perf_counter()
            trace = active
            try:
                return await function(*args, **kwargs)
            finally:
                if trace is not None:
                    trace.add(name, started)

        return wrapped

    @sqlalchemy.event.listens_for(db.engine.sync_engine, "before_cursor_execute")
    def before_cursor(_conn, _cursor, _statement, _params, ctx, _many):
        if active is not None:
            ctx.bench_sql_started = perf_counter()

    @sqlalchemy.event.listens_for(db.engine.sync_engine, "after_cursor_execute")
    def after_cursor(_conn, _cursor, _statement, _params, ctx, _many):
        if active is not None:
            active.add("sql_cursor", ctx.bench_sql_started)

    async def get(http, name, path="", **kwargs):
        nonlocal active
        active = trace = Trace()
        try:
            response = await http.get(BASE + path, **kwargs)
            require(response.status_code == 200, f"{name} returned HTTP {response.status_code}")
            return response.json(), (trace, (perf_counter() - trace.start) * 1000, len(response.content))
        finally:
            active = None

    cases = []
    try:
        await db.init_db()
        with (
            patch.object(imap_client._FolderIMAP4, "create_client", create_client),
            patch.object(imap_client.IMAPClient, "connect", timed(imap_client.IMAPClient.connect, "span_connect_auth")),
            patch.object(workspace, "load_thread", timed(workspace.load_thread, "span_history")),
            patch.object(workspace, "live_reader_subject", timed(workspace.live_reader_subject, "span_opening_subject")),
            patch.object(workspace, "count_live_threads", timed(workspace.count_live_threads, "span_counts")),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost", trust_env=False,
            ) as http:
                for size, length in product(args.folder_size, args.thread_size):
                    boxes = fixture(size, length)
                    first_position = ("INBOX", size)
                    history_positions = {
                        ("Filed", uid) for uid, message in boxes["Filed"].items()
                        if ROOT_ID in (message.fields[b"MESSAGE-ID"], message.fields.get(b"REFERENCES"))
                    }
                    # Expand the fixture's opening card, not an arbitrary tail card.
                    opening_position = min(history_positions, default=None)
                    await seed_db(db.engine, boxes, db, sqlalchemy)
                    for latency in args.latency_ms:
                        delay = latency / 1000
                        samples = defaultdict(list)
                        partial_responses = 0
                        for index in range(args.warmup + args.repeats):
                            catalog, cat = await get(http, "catalog", params={"unread": "deferred"})
                            require(catalog["move_enabled"] and len(catalog["folders"]) == len(boxes)
                                    and catalog["archive"]["messages_archived"] == sum(map(len, boxes.values())),
                                    "unexpected fixture catalog")
                            page, listing = await get(http, "list", "/threads", params={
                                "path": "INBOX", "live_only": "true", "counts": args.counts,
                            })
                            row = page["threads"][0]
                            require(page["total"] == size and page["order_mode"] == "received"
                                    and row["uids"] == [size],
                                    "unexpected fixture page")
                            detail, reader = await get(http, "detail", "/messages", params={
                                "path": "INBOX", "live_only": "true", "layout": "lazy",
                                "uid_validity": page["uid_validity"], "uids": ",".join(map(str, row["uids"])),
                            })
                            first, *tail = detail["messages"]
                            verify_location(first, first_position, "detail")
                            history = {card_position(card): card for card in tail}
                            require(first["image_email_id"] is not None and len(tail) == length - 1
                                    and len(history) == len(tail) and history.keys() == history_positions
                                    and all(card["body_binding"] and not card["body_text"] for card in tail),
                                    "unexpected fixture conversation")
                            for position, card in history.items():
                                verify_location(card, position, "history")
                            per_iteration = {"catalog": cat, "list": listing, "detail": reader}
                            first_text = reader[1]
                            if first["body_binding"]:
                                first, hydrate = await get(http, "hydrate_first", "/message-body", headers={
                                    "X-Mail-Body-Binding": first["body_binding"],
                                })
                                first_text += hydrate[1]
                                per_iteration["hydrate_first"] = hydrate
                            verify_body(first, first_position, boxes, "first body")
                            if opening_position is not None:
                                expanded, sample = await get(http, "expand", "/message-body", headers={
                                    "X-Mail-Body-Binding": history[opening_position]["body_binding"],
                                })
                                verify_body(expanded, opening_position, boxes, "expanded body")
                                per_iteration["expand"] = sample
                            if index >= args.warmup:
                                partial_responses += detail["partial"]
                                for name, sample in per_iteration.items():
                                    samples[name].append(sample)
                                samples["first_text_ms"].append(first_text)
                        first_text = samples.pop("first_text_ms")
                        cases.append({
                            "folder_size": size, "secondary_folder_size": len(boxes["Filed"]),
                            "thread_size": length, "latency_ms": latency, "partial_detail_responses": partial_responses,
                            "first_text_api_ms": percentiles(first_text),
                            "scenarios": {name: summarize(values) for name, values in samples.items()},
                        })
    finally:
        await db.engine.dispose()
    return cases


def bounded_int(lo, hi):
    def parse(value):
        n = int(value)
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"expected an integer from {lo} to {hi}")
        return n
    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder-size", type=bounded_int(1, 100_000), action="append",
                        help="INBOX size; repeat for a matrix (default: 200, 10000)")
    parser.add_argument("--thread-size", type=bounded_int(1, 30), action="append",
                        help="selected chain length; repeat (default: 3, 24)")
    parser.add_argument("--latency-ms", type=bounded_int(0, 100), action="append",
                        help="synthetic delay per IMAP reply and greeting; repeat (default: 0, 25)")
    parser.add_argument("--warmup", type=bounded_int(0, 100), default=1)
    parser.add_argument("--repeats", type=bounded_int(1, 1000), default=5)
    parser.add_argument("--counts", choices=("deferred", "full"), default="deferred")
    args = parser.parse_args()
    args.folder_size = args.folder_size or [200, 10_000]
    args.thread_size = args.thread_size or [3, 24]
    args.latency_ms = args.latency_ms or [0, 25]
    require(not any(k == "src" or k.startswith("src.") for k in sys.modules),
            "benchmark must run in a fresh interpreter")
    sys.path.insert(0, str(ROOT))

    def blocked(*_args, **_kwargs):
        raise BenchmarkError("network access disabled in benchmark")

    async def run_offline():
        # Install after the asyncio loop's local wakeup pipe has initialized.
        with (
            patch.object(socket, "getaddrinfo", blocked),
            patch.object(socket, "gethostbyname", blocked),
            patch.object(socket, "gethostbyname_ex", blocked),
            patch.object(socket, "gethostbyaddr", blocked),
            patch.object(socket.socket, "connect", blocked),
            patch.object(socket.socket, "connect_ex", blocked),
            patch.object(socket.socket, "sendto", blocked),
        ):
            return await benchmark(args)

    logging.disable(logging.CRITICAL)
    original = Path.cwd()
    with TemporaryDirectory(prefix="workspace-bench-") as directory:
        os.chdir(directory)
        try:
            Path("static").mkdir()  # main imports StaticFiles; ASGI never serves it here.
            runtime_env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
            with patch.dict(os.environ, {
                **runtime_env, "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
                "IMAP_ENABLED": "true", "IMAP_MOVE_ENABLED": "true", "MAIL_SYNC_ON_START": "true",
                "MAIL_STORAGE_PATH": str(Path(directory) / "synthetic-storage"),
                "IMAP_HOST": HOST, "IMAP_PORT": "993", "IMAP_USER": USER, "IMAP_PASSWORD": PASSWORD,
            }, clear=True):
                cases = asyncio.run(run_offline())
        finally:
            os.chdir(original)
    print(json.dumps({
        "measured": "Real workspace routes, ASGI serialization, IMAP client/protocol parsers and SQLAlchemy with seeded in-memory SQLite.",
        "synthetic": "Read-only in-process IMAP peer, fixture search/sort and configured per-reply delay. No network/TLS handshake, PostgreSQL, disk archive, lifespan workers, AI, HTTP wire or browser.",
        "timing": "Nearest-rank p50/p95; HTTP includes JSON decoding. IMAP phases time send to response delivery; span_* is inclusive and overlaps commands. SQL times the cursor, not session/pool/row mapping. first_text_api_ms sums detail and automatic first-card hydration when needed.",
        "reader_layout": "lazy",
        "counts": args.counts,
        "repeats": args.repeats,
        "warmup": args.warmup,
        "cases": cases,
    }, indent=2))


if __name__ == "__main__":
    try:
        main()
    except BenchmarkError as exc:
        raise SystemExit(f"Benchmark failed: {exc}") from None
    except Exception as exc:
        raise SystemExit(f"Benchmark failed: {type(exc).__name__}") from None
