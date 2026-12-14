import re
from contextlib import asynccontextmanager
from email import policy
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.api import workspace
from src.api.router import api_router
from src.api.security import protect_panel
from src.mail import live_attachments as attachments
from src.mail.folder_browse import BODY_LIMIT, parse_folder_messages
from src.mail.folders import MailboxFolder
from src.mail.imap_client import IMAPClient

PATH = "Входящие/Вложения"
EPOCH, UID = 23, 17
LOCATION = {"folder": PATH, "uid_validity": EPOCH, "uid": UID}
API = "/api/workspace/folders/attachments"
TTL = attachments.LIVE_PDF_TTL


def original(*, large=False, body="preview", parts=("first.bin", "second.bin")):
    message = EmailMessage(policy=policy.SMTP)
    # Use the same deterministic wire layout in all refresh calls.
    message.set_type("multipart/mixed")
    message.set_boundary("fixture")
    text = EmailMessage(policy=policy.SMTP)
    text.set_content(((body + ".") * 8 + "\n") * (20_000 if large else 1))
    message.attach(text)
    for name in parts:
        part = EmailMessage(policy=policy.SMTP)
        part.set_content(name.encode(), maintype="application", subtype="octet-stream")
        part.add_header("Content-Disposition", "attachment", filename=name)
        message.attach(part)
    return message.as_bytes()


def literal(raw, *, size=None, uid=UID):
    return [f"1 FETCH (BODY[]<0> {{{len(raw)}}}".encode(), raw, f" RFC822.SIZE {size or len(raw)} UID {uid})".encode()]


def card(lines, *, location=LOCATION, folder=PATH, uid=UID):
    message, = parse_folder_messages(lines, {uid})
    message.update(folder=folder, observed_location=location, mailbox_locations=[LOCATION], image_email_id=7)
    attachments.bind_live_attachments([message])
    return workspace.FolderMessage.model_validate(message).model_dump(mode="json")


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.8)
    monkeypatch.setattr(attachments, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.mark.parametrize("truncated", [False, True])
def test_context_and_details_are_stable_only_for_same_observation(monkeypatch, clock, truncated):
    raw = original(large=truncated)
    sample = raw[:BODY_LIMIT]
    lines = literal(sample, size=len(raw))
    first = card(lines)
    context = first["attachment_context"]
    assert re.fullmatch(r"[0-9a-f]{64}", context)
    assert first["attachment_location"] == LOCATION
    assert attachments.read_live_manifest(context) is None
    assert attachments.read_live_attachment(context) is None
    assert first["attachment_server_time"] == 1000
    assert first["attachment_expires_at"] == 1000 + TTL
    key = "manifest_binding" if truncated else "live_attachments"
    old_binding = first[key] if truncated else first[key][0]["binding"]
    reader = attachments.read_live_manifest if truncated else attachments.read_live_attachment
    clock.now = 1000 + TTL - 0.001
    assert reader(old_binding) is not None
    clock.now = 1000 + TTL
    assert reader(old_binding) is None
    refreshed = card(lines)
    assert refreshed["attachment_context"] == context
    assert refreshed["attachment_server_time"] == 1000 + TTL
    assert refreshed["attachment_expires_at"] == 1000 + TTL * 2
    assert refreshed[key] != first[key]
    assert card(lines, location={**LOCATION, "uid_validity": EPOCH + 1})["attachment_context"] != context
    assert card(lines, location={**LOCATION, "folder": PATH + "2"}, folder=PATH + "2")["attachment_context"] != context
    assert card(literal(sample, size=len(raw), uid=UID + 1), location={**LOCATION, "uid": UID + 1},
                uid=UID + 1)["attachment_context"] != context
    replacement = original(large=truncated, body="Preview")
    assert len(replacement) == len(raw)
    assert card(literal(replacement[:BODY_LIMIT], size=len(raw)))["attachment_context"] != context
    if truncated:
        assert card(literal(sample, size=len(raw) + 1))["attachment_context"] != context
    monkeypatch.setattr(workspace.settings, "imap_user", workspace.settings.imap_user + "-another")
    assert card(lines)["attachment_context"] != context


def test_no_attachment_context_from_alias_or_unissued_binding(monkeypatch, clock):
    lines = literal(original())
    for location in (None, {**LOCATION, "folder": "Other"}, {**LOCATION, "uid": UID + 1}):
        message = card(lines, location=location)
        assert message["attachment_context"] is message["attachment_location"] is message["attachment_expires_at"] is None
    monkeypatch.setattr(attachments, "LIVE_PDF_BINDING_MAX_LENGTH", 1)
    for lines in (lines, literal(original(large=True)[:BODY_LIMIT], size=BODY_LIMIT + 1)):
        message = card(lines)
        assert message["attachment_context"] is message["attachment_location"] is message["attachment_expires_at"] is None


def test_direct_details_take_earliest_signed_timestamp(monkeypatch):
    stamps = iter([1000.8, 1010.9, 1011.2])
    monkeypatch.setattr(attachments, "time", SimpleNamespace(time=lambda: next(stamps)))
    message = card(literal(original()))
    assert len(message["live_attachments"]) == 2
    assert message["attachment_expires_at"] == 1000 + TTL
    assert message["attachment_server_time"] == 1011


@pytest.fixture
def local_api(monkeypatch):
    folder = MailboxFolder(path=PATH, delimiter="/", selectable=True, wire_name=b"wire-folder")
    imap = IMAPClient("synthetic.invalid", 993, "synthetic", "unused")
    low = SimpleNamespace(uid=AsyncMock())
    imap.client = low
    monkeypatch.setattr(imap, "_while_connected", lambda command: command)
    monkeypatch.setattr(imap, "list_folders", AsyncMock(return_value=[folder]))
    monkeypatch.setattr(imap, "examine_folder", AsyncMock(return_value=(EPOCH, 1)))
    monkeypatch.setattr(workspace.settings, "imap_enabled", True)

    @asynccontextmanager
    async def session(*, timeout_seconds=20):
        yield imap

    monkeypatch.setattr(workspace, "imap_session", session)
    app = FastAPI()
    monkeypatch.setattr(workspace.settings, "app_auth_enabled", False)
    app.middleware("http")(protect_panel)
    app.include_router(api_router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
    return client, imap, low, folder


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["ok", "truncated", "empty", "epoch", "wrong-uid", "missing", "ambiguous", "bad-query"])
async def test_refresh_route_wins_over_binding_route_and_reads_only_exact_uid(local_api, clock, scenario):
    client, imap, low, folder = local_api
    raw = original(large=scenario == "truncated", parts=() if scenario == "empty" else ("first.bin", "second.bin"))
    earlier = card(literal(raw[:BODY_LIMIT], size=len(raw)))
    clock.now += TTL
    low.uid.return_value = SimpleNamespace(
        result="OK", lines=[*literal(raw[:BODY_LIMIT], size=len(raw), uid=UID + (scenario == "wrong-uid")), b"OK done"],
    )
    if scenario == "ambiguous":
        imap.list_folders.return_value = [folder, folder]
    params = {
        "path": PATH + "-missing" if scenario == "missing" else PATH,
        "uid_validity": EPOCH + (scenario == "epoch"),
        "uid": 0 if scenario == "bad-query" else UID,
    }
    async with client:
        response = await client.get(f"{API}/refresh", params=params)
    successful = scenario in {"ok", "truncated", "empty"}
    assert response.status_code == (200 if successful else {"epoch": 409, "bad-query": 422}.get(scenario, 404))
    if successful:
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert set(data) == {
            "attachments", "live_attachments", "manifest_binding",
            "attachment_context", "attachment_location", "attachment_expires_at", "attachment_server_time",
        }
        assert data["attachment_context"] == earlier["attachment_context"]
        assert data["attachment_server_time"] == earlier["attachment_server_time"] + TTL
        if scenario == "empty":
            assert data["attachment_context"] is data["attachment_location"] is data["attachment_expires_at"] is None
            assert data["manifest_binding"] is None and data["live_attachments"] == data["attachments"] == []
        else:
            assert data["attachment_location"] == LOCATION
            assert data["attachment_expires_at"] == earlier["attachment_expires_at"] + TTL
            key = "manifest_binding" if scenario == "truncated" else "live_attachments"
            assert data[key] and data[key] != earlier[key]
            assert data["attachments"] == ([] if scenario == "truncated" else ["first.bin", "second.bin"])
    if scenario == "bad-query":
        imap.list_folders.assert_not_awaited()
    else:
        imap.list_folders.assert_awaited_once()
    if successful or scenario in {"wrong-uid", "epoch"}:
        imap.examine_folder.assert_awaited_once_with(folder)
    else:
        imap.examine_folder.assert_not_awaited()
    if successful or scenario == "wrong-uid":
        low.uid.assert_awaited_once_with(
            "FETCH", str(UID), f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[]<0.{BODY_LIMIT}>)",
        )
    else:
        low.uid.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_requires_panel_auth_before_imap(local_api, monkeypatch):
    client, imap, _, _ = local_api
    monkeypatch.setattr(workspace.settings, "app_auth_enabled", True)
    async with client:
        response = await client.get(f"{API}/refresh", params={"path": PATH, "uid_validity": EPOCH, "uid": UID})
    assert response.status_code == 401
    imap.list_folders.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("section", [False, True])
@pytest.mark.parametrize("empty", [False, True])
async def test_manifest_expiry_is_earliest_part_link_not_parent_or_response_time(
    local_api, clock, monkeypatch, section, empty,
):
    client, imap, low, _ = local_api
    raw = original(large=True, parts=() if empty else ("first.bin", "second.bin"))
    size = attachments.MAX_ORIGINAL_BYTES + 1 if section else len(raw)
    parent = card(literal(raw[:BODY_LIMIT], size=size))
    if section:
        async def structure(_client, _reference):
            clock.now = 1010.8
            return SimpleNamespace(attachments=[] if empty else [None, None])

        monkeypatch.setattr(attachments, "verified_section_structure", structure)

        async def metadata(_client, _reference, _structure, part_id):
            clock.now = 1010.8 + 70 * part_id
            return SimpleNamespace(
                filename=f"part-{part_id}.bin", version=str(part_id) * 64,
                section=SimpleNamespace(number=str(part_id + 1), encoding="7bit"),
                unavailable_reason=lambda: None,
            )

        monkeypatch.setattr(attachments, "_read_section_metadata", metadata)
    else:
        async def fetch_original(*args):
            clock.now = 1010.8
            return raw

        monkeypatch.setattr(imap, "fetch_live_attachment_original", fetch_original)
    async with client:
        result = await client.get(f"{API}/manifest/{parent['manifest_binding']}")
        assert result.status_code == 200
        data = result.json()
        assert data["attachment_context"] == parent["attachment_context"]
        assert data["attachment_location"] == parent["attachment_location"] == LOCATION
        assert data["attachment_server_time"] == (1080 if section and not empty else 1010)
        if empty:
            assert data["attachment_expires_at"] is None
            assert data["live_attachments"] == data["attachments"] == []
            return
        assert data["attachment_expires_at"] == 1010 + TTL
        first, second = data["live_attachments"]
        assert ("section_version" if section else "original_sha256") in first
        clock.now = data["attachment_expires_at"] - 0.001
        assert attachments.read_live_attachment(first["binding"]) is not None
        clock.now = data["attachment_expires_at"]
        assert attachments.read_live_attachment(first["binding"]) is None
        assert (attachments.read_live_attachment(second["binding"]) is not None) is section
        assert (await client.get(f"{API}/{first['binding']}")).status_code == 404
        assert (await client.get(f"{API}/manifest/{parent['manifest_binding']}")).status_code == 404
    imap.list_folders.assert_awaited_once()
    low.uid.assert_not_awaited()
