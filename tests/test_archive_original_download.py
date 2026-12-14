import asyncio
from hashlib import sha256

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace
from src.config import settings
from src.db import get_db


_URL = "/api/workspace/archive/7/original"
_ORIGINAL = b"Subject: original\r\n\r\nSynthetic message body."


@pytest.fixture
def panel(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    root.mkdir()
    monkeypatch.setattr(settings, "mail_storage_path", str(root))
    digest = sha256(_ORIGINAL).hexdigest()
    path = root / digest[:2] / f"{digest}.eml"
    path.parent.mkdir()
    path.write_bytes(_ORIGINAL)

    class Database:
        stored_path = str(path)

        async def scalar(self, query):
            return self.stored_path

    db = Database()
    app = FastAPI()
    app.include_router(workspace.router, prefix="/api/workspace")
    app.dependency_overrides[get_db] = lambda: db
    return app, db, path


@pytest.mark.asyncio
async def test_download_metadata_and_full_body(panel):
    app, _, path = panel
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # The project's pinned FileResponse returns the full download for Range.
        response = await client.get(_URL, headers={"Range": "bytes=0-4"})
    assert response.status_code == 200
    assert response.content == _ORIGINAL
    assert response.headers["content-disposition"] == 'attachment; filename="message-7.eml"'
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == str(len(_ORIGINAL))
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["etag"] == f'"{path.stem}"'
    assert "last-modified" in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["same_length", "truncated", "missing", "legacy", "outside", "no_record"])
async def test_unavailable_original_fails_before_download(panel, tmp_path, damage):
    app, db, path = panel
    if damage == "same_length":
        path.write_bytes(b"X" * len(_ORIGINAL))
    elif damage == "truncated":
        path.write_bytes(_ORIGINAL[:-1])
    elif damage == "missing":
        path.unlink()
    elif damage == "legacy":
        db.stored_path = str(path.rename(path.with_name("historical-name.eml")))
    elif damage == "outside":
        outside = tmp_path / "other" / path.parent.name
        outside.mkdir(parents=True)
        db.stored_path = str(path.rename(outside / path.name))
    else:
        db.stored_path = None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(_URL)
    assert response.status_code == 404
    assert response.json() == {"detail": "Archived original not found"}
    assert "content-disposition" not in response.headers


async def receive_download(app, send):
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": _URL, "raw_path": _URL.encode(), "query_string": b"", "headers": [],
    }

    async def receive():
        await asyncio.Event().wait()

    await app(scope, receive, send)


@pytest.mark.asyncio
async def test_verified_bytes_survive_modification_after_response_start(panel):
    app, _, path = panel
    chunks = []

    async def send(event):
        if event["type"] == "http.response.start":
            assert event["status"] == 200
            path.write_bytes(b"Y" * len(_ORIGINAL))
        else:
            chunks.append(event["body"])

    await receive_download(app, send)
    assert b"".join(chunks) == _ORIGINAL
    assert path.read_bytes() != _ORIGINAL


@pytest.mark.asyncio
async def test_large_original_streams_in_chunks_without_attachment_limit(panel):
    app, db, original = panel
    chunk = b"a" * (1024 * 1024)
    digest = sha256()
    pending = original.parent / "pending"
    with pending.open("wb") as file:
        for _ in range(33):
            file.write(chunk)
            digest.update(chunk)
    filename = digest.hexdigest()
    path = original.parent.parent / filename[:2] / f"{filename}.eml"
    path.parent.mkdir(exist_ok=True)
    db.stored_path = str(pending.rename(path))

    received = sha256()
    size = 0
    largest_chunk = 0

    async def send(event):
        nonlocal size, largest_chunk
        if event["type"] == "http.response.start":
            assert event["status"] == 200
            assert dict(event["headers"])[b"content-length"] == str(33 * len(chunk)).encode()
        else:
            part = event["body"]
            received.update(part)
            size += len(part)
            largest_chunk = max(largest_chunk, len(part))

    await receive_download(app, send)
    assert received.digest() == digest.digest()
    assert size == 33 * len(chunk)
    assert 0 < largest_chunk < len(chunk)
