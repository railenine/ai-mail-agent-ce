from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import SecretStr

from src import __version__
from src.api.panel_login import COOKIE
from src.config import settings
from src.mail import compose_service
from src.main import app
from test_compose_api import panel  # noqa: F401
from test_new_compose import new
from test_panel_login import SAME, authenticator, begin_code, panel as login_panel, submit_code  # noqa: F401

PATH = "/api/workspace/capabilities"
FEATURES = {
    "compose.drafts": ["POST /compose/new", "GET /compose/new", "PUT /compose/{draft_id}"],
    "compose.queue": ["GET /compose/queue", "POST /compose/{draft_id}/queue", "POST /compose/{draft_id}/cancel"],
    "tasks.flags": ["GET /flag-tasks", "PATCH /flag-tasks"],
    "files.library": ["POST /file-library"],
    "hermes.chat": ["POST /mail-chat/jobs", "GET /mail-chat/jobs/{job_id}", "DELETE /mail-chat/jobs/{job_id}"],
    "hermes.documents.jobs.v1": ["POST /mail-chat/documents/preview", "POST /mail-chat/jobs"],
    "hermes.research.consent.v1": ["POST /mail-chat/jobs"],
    "updates": ["GET /updates", "POST /updates/check"],
    "tasks.flag_dates.v1": ["GET /flag-tasks"],
    "imap.sync.check.v1": ["POST /settings/sync/check", "GET /settings/sync/check/{check_id}"],
    "hermes.tasks.jobs.v1": ["POST /flag-tasks/assistant/jobs", "POST /flag-tasks/assistant/complete"],
    "hermes.documents.preview.v2": ["POST /mail-chat/documents/preview", "POST /mail-chat/jobs"],
    "hermes.sources.v1": ["GET /mail-chat/jobs/{job_id}"],
    "sessions.devices.v1": ["GET /devices", "DELETE /devices/{device_id}"],
    "archive.sync.cursor.v1": ["POST /archive/sync"],
    "archive.sync.threads.v1": ["POST /archive/sync/threads"],
    "tasks.archive_follow_up.cas.v1": ["PATCH /api/emails/{email_id}/follow-up/conditional"],
}


@pytest.fixture
def configured(monkeypatch):
    for key, value in {
        "smtp_host": "out.example.test", "smtp_port": 465, "smtp_user": "synthetic-id",
        "smtp_from_address": "sender@example.test", "smtp_password": "fixture-only",
        "imap_enabled": False, "hermes_api_url": "", "hermes_api_key": SecretStr(""),
    }.items():
        monkeypatch.setattr(settings, key, value)
    constructor = Mock(side_effect=AssertionError("Discovery must not probe SMTP"))
    monkeypatch.setattr("aiosmtplib.SMTP", constructor)
    return constructor


async def test_cookie_required_even_for_basic_and_loopback(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "tester")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("synthetic-owner-secret"))
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(""))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost") as client:
        assert (await client.get(PATH)).status_code == 401
        basic = await client.get(PATH, auth=("tester", "synthetic-owner-secret"))
        assert basic.status_code == 403 and "features" not in basic.json()
        monkeypatch.setattr(settings, "app_auth_enabled", False)
        assert (await client.get(PATH)).status_code == 403


async def test_second_factor_and_revocation(login_panel, authenticator, configured):
    login, _ = login_panel
    challenge = await begin_code(login)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost") as client:
        assert (await client.get(PATH)).status_code == 401
        assert (await submit_code(login, challenge, "287082")).status_code == 303
        client.cookies.set(COOKIE, login.cookies[COOKIE])
        assert (await client.get(PATH)).status_code == 200
        assert (await login.post("/logout", headers=SAME)).status_code == 303
        assert (await client.get(PATH)).status_code == 401
    configured.assert_not_called()


async def test_only_public_fields_and_protocols_are_returned(panel, configured, monkeypatch):
    response = await panel.http.get("../capabilities")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    data = response.json()
    features = data.pop("features")
    assert set(features) == FEATURES.keys() and len(features) == len(FEATURES)
    routes = {(method, r.path) for r in app.routes for method in getattr(r, "methods", ())}
    for feature in features:
        for operation in FEATURES[feature]:
            method, path = operation.split()
            assert (method, path if path.startswith("/api/") else "/api/workspace" + path) in routes, feature
    assert data == {
        "api_version": 1, "server_version": __version__, "outgoing_configured": True,
        "imap_enabled": False, "hermes_configured": False,
    }
    monkeypatch.setattr(settings, "hermes_api_url", "https://model.example.test")
    assert (await panel.http.get("../capabilities")).json()["hermes_configured"] is False
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("synthetic-model-key"))
    monkeypatch.setattr(settings, "imap_enabled", True)
    assert (await panel.http.get("../capabilities")).json() == {
        **data, "features": features, "hermes_configured": True, "imap_enabled": True,
    }
    assert (await panel.http.post("../capabilities")).status_code == 405
    configured.assert_not_called()
    panel.deliver.assert_not_awaited()


async def test_drafts_do_not_require_outgoing_configuration(panel, configured, monkeypatch):
    monkeypatch.setattr(settings, "smtp_password", "")
    assert (await panel.http.get("../capabilities")).json()["outgoing_configured"] is False
    draft = await new(panel)
    fields = dict(to=[], cc=[], bcc=[], subject="Draft", body="Text", version=draft["version"])
    assert (await panel.http.put(draft["id"], json=fields)).status_code == 200
    monkeypatch.setattr(settings, "smtp_password", "fixture-only")
    assert (await panel.http.get("../capabilities")).json()["outgoing_configured"] is True
    assert (await panel.http.get(draft["id"])).json()["body"] == "Text"
    configured.assert_not_called()
    panel.deliver.assert_not_awaited()


@pytest.mark.parametrize(("field", "value"), [
    ("smtp_host", " "), ("smtp_host", "smtp.example.com"),
    ("smtp_user", ""), ("smtp_user", "user@example.com"), ("smtp_password", ""),
    ("smtp_password", "changeme"),
    ("smtp_from_address", ""), ("smtp_from_address", "invalid address"),
])
async def test_discovery_matches_delivery_validation(configured, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    assert compose_service.outgoing_configured() is False
    with pytest.raises(compose_service.DeliveryRejected):
        await compose_service.deliver(b"fixture", ["reader@example.test"])
    configured.assert_not_called()


@pytest.mark.parametrize(("field", "value"), [
    ("smtp_port", 0), ("smtp_port", 65536), ("smtp_password", " "), ("smtp_password", "your-mail-app-password"),
])
def test_incomplete_setup(configured, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    assert compose_service.outgoing_configured() is False
    configured.assert_not_called()


async def test_password_is_passed_to_transport_unchanged(configured, monkeypatch):
    password = " changeme "
    monkeypatch.setattr(settings, "smtp_password", password)
    monkeypatch.setattr(settings, "smtp_auth_method", "auto")
    configured.side_effect = None
    smtp = configured.return_value
    smtp.connect = AsyncMock()
    smtp.login = AsyncMock(side_effect=OSError("offline"))
    assert compose_service.outgoing_configured() is True
    with pytest.raises(compose_service.DeliveryRejected):
        await compose_service.deliver(b"fixture", ["reader@example.test"])
    smtp.login.assert_awaited_once_with(settings.smtp_user, password)


async def test_network_failure_does_not_change_configured_status(configured, monkeypatch):
    monkeypatch.setattr(settings, "smtp_from_address", "")
    monkeypatch.setattr(settings, "smtp_user", "sender@example.test")
    configured.side_effect = None
    configured.return_value.connect = AsyncMock(side_effect=OSError("offline"))
    assert compose_service.outgoing_configured() is True
    configured.assert_not_called()
    with pytest.raises(compose_service.DeliveryRejected):
        await compose_service.deliver(b"fixture", ["reader@example.test"])
    assert compose_service.outgoing_configured() is True
    configured.assert_called_once()
