"""Exercise the D5 editor through Chromium with real local drafts and a controlled Hermes reply."""

import asyncio
import json
import os
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import uvicorn
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from smoke_queue import ROOT, mail_fixture
from src.api import archive_assist, compose, compose_rewrite, compose_signature, draft_review
from src.config import settings
from src.db import ArchivedFolderMembership, ComposeDraft, Email, get_engine, init_db
from src.db.draft_attachments import ComposeDraftFile


async def run(temp, chrome, node):
    engine = get_engine("sqlite+aiosqlite:///" + str(temp / "editor.db"))
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    sample = bytes(range(256)) * 13
    (temp / "Заказ.bin").write_bytes(sample)
    app = mail_fixture(sessions)
    app.include_router(compose_rewrite.router, prefix="/api/workspace")
    app.include_router(draft_review.router, prefix="/api/workspace")
    quote = "Confirmed X-15 at 11 EUR. When is delivery?"
    answer = json.dumps({"items": [
        {"kind": "price", "token": "12 EUR", "expected": "11 EUR", "text": "Цена отличается.",
         "sources": [{"id": 1, "quote": quote}]},
        {"kind": "question", "text": "Дата поставки не указана.", "sources": [{"id": 1, "quote": quote}]},
    ]}, ensure_ascii=False)
    overview = AsyncMock(return_value=(answer, False))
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
        ), patch.object(compose_rewrite, "complete", complete), patch.object(archive_assist, "complete", overview), patch.object(
            compose.service, "deliver", new_callable=AsyncMock,
        ) as transport:
            await init_db(engine)
            async with sessions() as db:
                now = datetime.now(UTC)
                db.add(Email(id=1, message_id="<fixture@example.test>", sender="Charles <charles@example.test>",
                             subject="Product", received_at=now, raw_archive_path="synthetic/1.eml", body_text=quote))
                await db.flush()
                db.add(ArchivedFolderMembership(email_id=1, folder="INBOX"))
                for width in (1440, 390):
                    uid = f"answer-{width}"
                    db.add(ComposeDraft(id=uid, owner=compose.owner_key(), mode="reply", source={"archive_id": 1},
                                        source_archive_id=1, lookup_key=uid, active_key=uid, version=1, status="draft",
                                        updated_at=now, to=["charles@example.test"], cc=[], bcc=[], subject="Re: Product",
                                        body="X-15 at 12 EUR.\n-- \nPrivate signature", body_html=(
                                            "X-15 at <b>12 EUR</b>.<br>-- <br>Private signature"),
                                        attachments=[], attachment_ids=[], uploads=[]))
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
                assert overview.await_count == 4
                for call in overview.await_args_list:
                    assert json.loads(call.args[0][-1]["content"])["draft"] == "X-15 at 12 EUR."
                for text in prompts:
                    assert "Спасибо" in text and "N-24" in text
                    assert not any(token in text for token in ("signature", "@example.test", "Заказ.bin"))
                async with sessions() as db:
                    answers = (await db.scalars(select(ComposeDraft).where(ComposeDraft.mode == "reply"))).all()
                    assert len(answers) == 2 and all(r.status == "draft" and "<b>11 EUR</b>" in r.body_html
                                                     and "Private signature" in r.body for r in answers)
                    rows = (await db.scalars(select(ComposeDraft).where(ComposeDraft.mode == "new"))).all()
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
