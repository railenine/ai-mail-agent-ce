"""Preview Hermes edits against a saved, owner-scoped draft. No network or mail delivery."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from src.api import compose_rewrite as editor, panel_login
from src.config import settings
from test_compose_api import open_draft, panel  # noqa: F401
from test_wait_reply import fields, save

pytestmark = pytest.mark.asyncio


@pytest.fixture
def hermes(monkeypatch):
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.example.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fixture"))
    mock = AsyncMock(return_value=("Proposed text", False))
    monkeypatch.setattr(editor, "complete", mock)
    return mock


async def request(panel, draft, action="proofread", **fields):
    return await panel.http.post(draft["id"] + "/rewrite", json={
        "action": action, "version": draft["version"], **fields,
    })


@pytest.mark.parametrize("options,expected", [
    ({"action": "translate", "language": "en", "tone": "business"}, "английский"),
    ({"action": "translate", "language": "zh"}, "китайский"),
    ({"action": "tone", "tone": "friendly"}, "дружелюбный"),
    ({"action": "shorten", "language": None, "tone": None}, "короче"),
    ({"action": "proofread"}, "опечатки"),
])
async def test_preview_only_sends_own_text(panel, hermes, options, expected):
    forward = await open_draft(panel, "forward")
    text = "Проверьте N-24.\n\nСсылка https://example.test/a?b=1"
    tail = "\n\n-- \t\nPrivate signature\n\n---------- Пересылаемое письмо ----------\nPrivate original"
    data = fields(body=text + tail, attachment_ids=[2])
    draft = (await panel.http.put(forward["id"], json=data)).json()
    proposal = "Please check N-24.\n\nLink https://example.test/a?b=1"
    hermes.return_value = (proposal, False)
    result = await request(panel, draft, **options)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
    assert result.json() == {"text": proposal, "version": draft["version"]}
    messages, = hermes.await_args.args
    assert len(messages) == 2 and expected in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == {"text": text}
    assert (await panel.http.get(draft["id"])).json() == draft
    panel.copy.assert_not_awaited()
    panel.deliver.assert_not_awaited()


async def test_forward_without_signature_stops_at_boundary(panel, hermes):
    draft = await save(panel, body="Text\r\n\r\n---------- Пересылаемое письмо ----------\r\nOriginal")
    assert (await request(panel, draft)).status_code == 200
    assert json.loads(hermes.await_args.args[0][-1]["content"]) == {"text": "Text"}


@pytest.mark.parametrize("text", [
    "\n\n-- \nSignature only", "Reply\n> History", "Reply\nOn Monday, Carol wrote:\nHistory",
    "Reply\n\nBest regards,\nOwner", "x" * (editor.TARGET_BUDGET + 1),
])
async def test_no_quote_leak_or_loss(panel, hermes, text):
    draft = await save(panel, body=text)
    assert (await request(panel, draft)).status_code == 422
    hermes.assert_not_awaited()


@pytest.mark.parametrize("options", [
    {"action": "translate"}, {"action": "tone"}, {"action": "send"},
    {"action": "shorten", "language": "en"}, {"action": "proofread", "body": "Override saved text"},
])
async def test_invalid_operation(panel, hermes, options):
    draft = await save(panel)
    assert (await request(panel, draft, **options)).status_code == 422
    hermes.assert_not_awaited()


@pytest.mark.parametrize("before,after", [
    ("N-24", "A-24"), ("-25", "25"), ("ABC-USB", "USB-ABC"), ("20%", "20"),
    ("https://example.test/1", "https://other.example.test/1"),
    ("test@example.test", "somebody@example.test"), ("1 2 2", "1 2"), ("3,50", "3 50"),
])
async def test_protected_values(panel, hermes, before, after):
    draft = await save(panel, body="Fine " + before)
    hermes.return_value = ("Ok " + after, False)
    assert (await request(panel, draft)).status_code == 422
    assert (await panel.http.get(draft["id"])).json() == draft


async def test_owner_session_only_and_no_stale_or_queued_draft(panel, hermes, monkeypatch):
    draft = await save(panel)
    with monkeypatch.context() as owner_change:
        owner_change.setattr(settings, "app_auth_username", "other-owner")
        assert (await request(panel, draft)).status_code == 404
    with monkeypatch.context() as auth:
        auth.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
        auth.setattr(panel_login, "valid_credentials", lambda user, password: True)
        result = await panel.http.post(draft["id"] + "/rewrite", auth=("cli", "test"),
                                       json={"action": "proofread", "version": draft["version"]})
        assert result.status_code == 403
    assert (await request(panel, draft, version=1)).status_code == 409
    queued = await panel.http.post(draft["id"] + "/queue", json={"version": draft["version"]})
    assert queued.status_code == 202
    assert (await request(panel, queued.json())).status_code == 409
    hermes.assert_not_awaited()


async def test_another_browser_edited_while_hermes_was_running(panel, hermes):
    draft = await save(panel)

    async def concurrent_edit(messages):
        update = fields(body="Changed by hand", version=draft["version"])
        assert (await panel.http.put(draft["id"], json=update)).status_code == 200
        return "Old answer", False

    hermes.side_effect = concurrent_edit
    assert (await request(panel, draft)).status_code == 409
    assert (await panel.http.get(draft["id"])).json()["body"] == "Changed by hand"


async def test_capacity_config_and_invalid_completions(panel, hermes, monkeypatch):
    draft = await save(panel)
    with monkeypatch.context() as setup:
        setup.setattr(settings, "hermes_api_url", "")
        assert (await request(panel, draft)).status_code == 503
    with monkeypatch.context() as busy:
        busy.setattr(editor, "_slots", asyncio.Semaphore(0))
        assert (await request(panel, draft)).status_code == 429
    hermes.assert_not_awaited()
    for answer in [("cut", True), (" ", False), ("body\r\n-- \r\nsignature", False), ("body\n> quote", False), ("\x00", False)]:
        hermes.return_value = answer
        assert (await request(panel, draft)).status_code == 502


async def test_disconnect_cancels_model_request(hermes):
    aborted = asyncio.Event()

    async def blocked(messages):
        try:
            await asyncio.sleep(10)
        finally:
            aborted.set()

    hermes.side_effect = blocked
    disconnected = AsyncMock(side_effect=[False, True])
    with pytest.raises(HTTPException) as exc:
        await editor._suggest([], SimpleNamespace(is_disconnected=disconnected))
    assert exc.value.status_code == 499 and aborted.is_set()
