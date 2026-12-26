"""Exercise the D5 editor through Chromium with real local drafts and a controlled Hermes reply."""

import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import uvicorn
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from smoke_queue import ROOT, mail_fixture
from src.api import compose, compose_rewrite, compose_signature
from src.config import settings
from src.db import ComposeDraft, Email, get_engine, init_db
from src.db.draft_attachments import ComposeDraftFile


async def run(temp, chrome, node):
    engine = get_engine("sqlite+aiosqlite:///" + str(temp / "editor.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    sample = bytes(range(256)) * 13
    (temp / "Заказ.bin").write_bytes(sample)
    app = mail_fixture(sessions)
    app.include_router(compose_rewrite.router, prefix="/api/workspace")
    prompts = []
    waiting, release = asyncio.Event(), asyncio.Event()

    async def complete(messages):
        text = json.loads(messages[-1]["content"])["text"]
        prompts.append(text)
        if len(prompts) % 2 == 0:
            # Race a manual edit against the second suggestion on each device.
            release.clear()
            waiting.set()
            try:
                await asyncio.wait_for(release.wait(), 20)
            finally:
                waiting.clear()
        return text.replace("Спасибо", "Thank you").replace("Файл во вложении.", "File attached."), False

    @app.get("/fixture/waiting")
    async def pending():
        return waiting.is_set()

    @app.post("/fixture/release")
    async def finish():
        release.set()
        return True

    try:
        with socket.socket() as sock, patch.multiple(
            settings, smtp_from_address="owner@example.test", smtp_host="127.0.0.1",
            smtp_user="owner@example.test", smtp_password="fixture", imap_host="127.0.0.1",
            imap_user="owner@example.test", imap_password="fixture", imap_enabled=False,
            mail_storage_path=str(temp), hermes_api_url="http://127.0.0.1:1/v1", hermes_api_key=SecretStr("fixture"),
        ), patch.object(compose_rewrite, "complete", complete), patch.object(
            compose.service, "deliver", new_callable=AsyncMock,
        ) as transport:
            await init_db(engine)
            async with sessions() as db:
                db.add(Email(message_id="<fixture@example.test>", sender="Charles <charles@example.test>"))
                await compose_signature.set_signature(
                    compose_signature.Signature(text="Main signature", enabled=True, version=0), db,
                )
            sock.bind(("127.0.0.1", 0))
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Browser fixture did not start")
                    await asyncio.sleep(.04)
                proc = await asyncio.create_subprocess_exec(
                    node, str(ROOT / "scripts/smoke_editor.mjs"), chrome, str(sock.getsockname()[1]), str(temp))
                if await proc.wait():
                    raise RuntimeError("Editor browser scenario failed")
                transport.assert_not_awaited()
                assert len(prompts) == 4
                for text in prompts:
                    assert "Спасибо" in text and "N-24" in text
                    assert not any(token in text for token in ("signature", "@example.test", "Заказ.bin"))
                async with sessions() as db:
                    rows = (await db.scalars(select(ComposeDraft))).all()
                    assert {row.subject for row in rows} == {"Editor 1440", "Editor 390"}
                    for row in rows:
                        assert row.status == "draft" and row.to == ["charles@example.test"]
                        assert "Ручная правка" in row.body and "Thank you" not in row.body
                        assert "<b>Спасибо</b>" in row.body_html
                        assert row.body.count("signature") == 1
                        assert len(row.uploads) == 1 and row.uploads[0].name == "Заказ.bin"
                        assert await db.scalar(select(ComposeDraftFile.payload).where(
                            ComposeDraftFile.draft_id == row.id)) == sample
                print("PASS B3 server drafts, preserved edits, isolated prompts and unchanged file bytes")
            finally:
                release.set()
                server.should_exit = True
                await serving
                await compose.close_deliveries()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    os.chdir(ROOT)
    with TemporaryDirectory() as temp_dir:
        asyncio.run(run(Path(temp_dir), sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "node"))
