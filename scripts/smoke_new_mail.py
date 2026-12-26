"""Exercise the actual editor and draft API using a temporary archive and an in-memory mail sink."""

import asyncio
import os
import socket
import sys
from email import policy
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory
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
from src.db import Email, get_db, get_engine, init_db
from src.db.followup import ReplyWait


async def run(temp, chrome, node):
    engine = get_engine("sqlite+aiosqlite:///" + str(temp / "fixture.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    async with sessions() as db:
        db.add(Email(message_id="browser-fixture", sender="Charles <charles@example.test>",
                     recipients=["Chris <chris@example.test>"]))
        await db.commit()
    fixture = FastAPI()
    fixture.mount("/static", StaticFiles(directory=ROOT / "static"))
    for api in (compose, compose_attachments, compose_signature, recipient_suggestions):
        fixture.include_router(api.router, prefix="/api/workspace")

    async def session():
        async with sessions() as db:
            yield db
    fixture.dependency_overrides[get_db] = session
    fixture.dependency_overrides[compose.require_owner_session] = lambda: None
    html = (ROOT / "design/mail-workspace.html").read_text(encoding="utf-8").replace(
        "</head>", '<meta name="mail-draft-scope" content="' + "1"*64 + '"></head>')

    @fixture.get("/")
    def home():
        return HTMLResponse(html)

    @fixture.get("/api/workspace/folders")
    def folders():
        return {"enabled":True, "reader_account_context":"fixture", "archive":{"state":"ready","messages_archived":1},
                "folders":[{"path":"INBOX", "kind":"inbox", "selectable":True, "archive_ready":True}]}

    @fixture.get("/api/workspace/folders/threads")
    def threads():
        return {"threads":[], "archived":True, "total":0, "scanned":0, "uid_validity":41, "has_more":False}

    fixture.get("/api/workspace/agent-folders")(lambda: [])
    fixture.get("/api/tasks/")(lambda: [])
    sample = bytes(range(256)) * 6144
    (temp / "Заказ.bin").write_bytes(sample)
    (temp / "omit.txt").write_text("remove this file", encoding="ascii")
    try:
        with socket.socket() as sock, patch.object(settings, "smtp_from_address", "owner@example.test"), \
                patch.object(compose.service, "deliver", new_callable=AsyncMock) as sink, \
                patch.object(compose.service, "store_sent", new_callable=AsyncMock, return_value="Sent"):
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(fixture, log_level="error", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Browser fixture did not start")
                    await asyncio.sleep(.04)
                proc = await asyncio.create_subprocess_exec(node, str(ROOT / "scripts/smoke_new_mail.mjs"),
                    chrome, str(sock.getsockname()[1]), str(temp))
                if await proc.wait():
                    raise RuntimeError("New-mail browser scenario failed")
                assert sink.await_count == 2
                async with sessions() as db:
                    waits = {wait.message_id: wait for wait in await db.scalars(select(ReplyWait))}
                assert len(waits) == 2
                for args in sink.await_args_list:
                    raw, recipients = args.args
                    mime = BytesParser(policy=policy.default).parsebytes(raw)
                    wait = waits[str(mime["Message-ID"])]
                    assert wait.recipient == "chris@example.test" and wait.remind_on.isoformat() == "2040-02-29"
                    assert wait.timezone and b"2040-02-29" not in raw
                    assert recipients == ["charles@example.test", "chris@example.test"]
                    assert str(mime["Cc"]) == "chris@example.test"
                    assert mime.get_body(preferencelist=("plain",)).get_content().count("Fixture contact") == 1
                    assert "Bold order" in mime.get_body(preferencelist=("plain",)).get_content()
                    rich = mime.get_body(preferencelist=("html",)).get_content()
                    assert "<b>Bold order</b>" in rich and "italic</i>" in rich
                    assert "Line two<br><br>After blank" in rich
                    attachment, = mime.iter_attachments()
                    assert attachment.get_filename() == "Заказ.bin" and attachment.get_payload(decode=True) == sample
            finally:
                server.should_exit = True
                await serving
    finally:
        await engine.dispose()


if __name__ == "__main__":
    os.chdir(ROOT)
    with TemporaryDirectory() as temp_dir:
        asyncio.run(run(Path(temp_dir), sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "node"))
