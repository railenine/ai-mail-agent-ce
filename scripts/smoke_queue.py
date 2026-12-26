"""Exercise the D5 queue with a real worker and SQLite, offline IMAP and SMTP sinks."""

import asyncio
import os
import socket
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, patch

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.api import compose, compose_attachments, compose_signature, recipient_suggestions
from src.config import settings
from src.db import ComposeDraft, Email, ReplyWait, get_db, get_engine, init_db
from src.mail.delivery_queue import delivery_worker


def mail_fixture(sessions):
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=ROOT / "static"))
    for api in (compose, compose_attachments, compose_signature, recipient_suggestions):
        app.include_router(api.router, prefix="/api/workspace")

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = session
    app.dependency_overrides[compose.require_owner_session] = lambda: None
    app.state.delivery_wakeup = asyncio.Event()
    html = (ROOT / "design/mail-workspace.html").read_text(encoding="utf-8").replace(
        "</head>", '<meta name="mail-draft-scope" content="' + "1" * 64 +
        '"><meta name="mail-delivery" content="enabled"></head>')

    @app.get("/")
    def home():
        return HTMLResponse(html)

    @app.get("/api/workspace/folders")
    def folders():
        return {"enabled": True, "reader_account_context": "fixture",
                "archive": {"state": "ready", "messages_archived": 1},
                "folders": [{"path": "INBOX", "kind": "inbox", "selectable": True, "archive_ready": True}]}

    @app.get("/api/workspace/folders/threads")
    def threads():
        return {"threads": [], "archived": True, "total": 0, "scanned": 0, "uid_validity": 41, "has_more": False}

    app.get("/api/workspace/agent-folders")(lambda: [])
    app.get("/api/tasks/")(lambda: [])
    return app


async def run(temp, chrome, node):
    engine = get_engine("sqlite+aiosqlite:///" + str(temp / "queue.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    await init_db(engine)
    async with sessions() as db:
        db.add(Email(message_id="<fixture@example.test>", sender="Charles <charles@example.test>"))
        await db.commit()
    sample = bytes(range(256)) * 13
    (temp / "Заказ.bin").write_bytes(sample)
    app = mail_fixture(sessions)
    deliveries = []
    enqueued = []

    @app.middleware("http")
    async def record_enqueue(request, call_next):
        if request.method == "POST" and request.url.path.endswith("/queue"):
            payload = await request.json()
            if "scheduled_at" in payload:
                assert "delay_seconds" not in payload
            enqueued.append((monotonic(), payload.get("delay_seconds")))
        return await call_next(request)

    async def accept(raw, recipients):
        deliveries.append((monotonic(), BytesParser(policy=policy.default).parsebytes(raw), recipients))

    try:
        with socket.socket() as sock, patch.multiple(
            settings, smtp_from_address="owner@example.test", smtp_host="127.0.0.1",
            smtp_user="owner@example.test", smtp_password="fixture", imap_host="127.0.0.1",
            imap_user="owner@example.test", imap_password="fixture", imap_enabled=False,
            mail_storage_path=str(temp), smtp_sent_copy_mode="append",
        ), patch.object(compose.service, "deliver", accept), patch.object(
            compose.service, "store_sent", new_callable=AsyncMock, return_value="Sent",
        ) as copies:
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            worker = asyncio.create_task(delivery_worker(sessions, app.state.delivery_wakeup))
            try:
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Browser fixture did not start")
                    await asyncio.sleep(.04)
                proc = await asyncio.create_subprocess_exec(
                    node, str(ROOT / "scripts/smoke_queue.mjs"), chrome, str(sock.getsockname()[1]), str(temp))
                if await proc.wait():
                    raise RuntimeError("Queue browser scenario failed")
                # The last browser is already closed. Only the server can send it now.
                async with asyncio.timeout(30):
                    while True:
                        if worker.done():
                            await worker
                            raise RuntimeError("Delivery worker stopped")
                        async with sessions() as db:
                            rows = (await db.scalars(select(ComposeDraft))).all()
                            if len(rows) == 4 and all(r.status == "sent" for r in rows):
                                waits = {w.message_id: w for w in await db.scalars(select(ReplyWait))}
                                break
                        await asyncio.sleep(.1)
                assert len(deliveries) == copies.await_count == 4 and len(waits) == 2
                assert [delay for _, delay in enqueued] == [60, 0, None, 10, 10] * 2
                for i, width in enumerate((1440, 390)):
                    immediate, delayed = deliveries[2*i:2*i+2]
                    assert str(immediate[1]["Subject"]) == f"Immediate {width}"
                    assert immediate[0] - enqueued[5*i+1][0] < 5, "Immediate mail waited for an undo window"
                    delivered, msg, recipients = delayed
                    assert str(msg["Subject"]) == f"Edited {width}"
                    assert delivered - enqueued[5*i+4][0] >= 10, "SMTP called before the undo window elapsed"
                    assert recipients == ["charles@example.test"]
                    assert waits[str(msg["Message-ID"])].recipient == "charles@example.test"
                    assert "Keep this body" in msg.get_body(preferencelist=("plain",)).get_content()
                    uploaded, = msg.iter_attachments()
                    assert uploaded.get_filename() == "Заказ.bin" and uploaded.get_payload(decode=True) == sample
                print("PASS server delivery after browser closure, correct uploads, edit and one copy per sent message")
            finally:
                server.should_exit = True
                await serving
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                await compose.close_deliveries()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    os.chdir(ROOT)
    with TemporaryDirectory() as temp_dir:
        asyncio.run(run(Path(temp_dir), sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "node"))
