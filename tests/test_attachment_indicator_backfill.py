from email.message import EmailMessage

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts.index_attachment_indicators import index_archive
from src.db import Email, get_engine, init_db
from src.mail.archive import save_original


@pytest.mark.asyncio
async def test_backfill_verifies_slots_and_preserves_old_download_metadata(tmp_path):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    await init_db(engine)
    try:
        mime = EmailMessage()
        mime.set_content("Test")
        mime.add_attachment(b"image", maintype="image", subtype="png", filename="logo.png",
                            disposition="inline", cid="<logo>")
        mime.add_attachment(b"content", maintype="image", subtype="png", filename="photo.png")
        path, _ = save_original(str(tmp_path), mime.as_bytes())
        slots = [{"filename": "logo.png"}, {"filename": "photo.png", "download_part_id": 1}]
        async with sessions.begin() as db:
            for key, items in enumerate([slots, list(reversed(slots))], 1):
                db.add(Email(id=key, sender="a@test", message_id=f"<{key}@test>", raw_archive_path=path,
                             attachments_metadata=items))
        preview = await index_archive(sessions, str(tmp_path))
        assert preview == {"candidates": 2, "verified": 1, "unverified": 1}
        assert (await index_archive(sessions, str(tmp_path), apply=True))["updated"] == 1
        assert (await index_archive(sessions, str(tmp_path), apply=True))["updated"] == 0
        async with sessions() as db:
            assert (await db.get(Email, 1)).attachments_metadata == [
                {**slots[0], "is_attachment": False}, {**slots[1], "is_attachment": True},
            ]
            assert (await db.get(Email, 2)).attachments_metadata == list(reversed(slots))
    finally:
        await engine.dispose()
