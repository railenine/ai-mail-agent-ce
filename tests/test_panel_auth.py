import httpx
import pytest
from pydantic import SecretStr

from src.api.security import validate_panel_auth
from src.config import Settings, settings
from src.main import app


@pytest.mark.asyncio
async def test_login_brand_is_available_before_sign_in(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        page = await client.get("/login")
        logo = "/static/mail-logo.svg?v=swallow-1"
        icon = "/static/mail-bird.svg?v=swallow-1"
        assert page.status_code == 200 and f'src="{logo}"' in page.text
        assert f'rel="icon" type="image/svg+xml" href="{icon}"' in page.text
        for url in (logo, icon):
            asset = await client.get(url)
            assert asset.status_code == 200 and asset.headers["content-type"].startswith("image/svg+xml")
            assert "<title>Ласточка</title>" in asset.text
            assert ("<rect " in asset.text) == (url == icon)
            assert (await client.head(url)).status_code == 200
            assert (await client.post(url)).status_code == 401
        assert (await client.get("/static/mail-workspace.js")).status_code == 401


@pytest.mark.asyncio
async def test_auth_covers_panel_docs_health_and_mail_api(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "tester")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("fake-password-for-tests"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        for path in (
            "/", "/workspace", "/static/index.html", "/docs", "/health", "/api/emails/",
            "/api/workspace/threads", "/api/workspace/folders", "/api/workspace/folders/threads",
            "/api/workspace/folders/messages", "/api/workspace/archive/1/attachments/0",
        ):
            response = await client.get(path)
            assert response.status_code == 401
            assert response.headers["www-authenticate"].startswith("Basic")

        assert (await client.get("/health", auth=("tester", "wrong"))).status_code == 401
        assert (await client.get("/health", headers={"Authorization": "Basic !!!"})).status_code == 401
        credentials = ("tester", "fake-password-for-tests")
        response = await client.get("/", auth=credentials)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-frame-options"] == "DENY"
        for origin, status in (("https://other.example", 403), ("http://localhost", 422)):
            response = await client.post(
                "/api/emails/archive-trash", auth=credentials, headers={"Origin": origin}, json={},
            )
            assert response.status_code == status


@pytest.mark.asyncio
async def test_auth_disabled_allows_only_local_requests_with_trusted_host(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    remote = httpx.ASGITransport(app=app, client=("192.0.2.1", 54321))
    async with httpx.AsyncClient(transport=remote, base_url="http://localhost") as client:
        assert (await client.get("/health")).status_code == 403

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["imap_connected"] is False
        assert (await client.get("/health", headers={"Host": "other.example"})).status_code == 400


def test_auth_rejects_missing_password_at_startup(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_password", SecretStr(""))
    with pytest.raises(RuntimeError, match="at least 16"):
        validate_panel_auth()


@pytest.mark.parametrize("seed", ["", "a" * 32, "1" * 32, "A" * 31, "A" * 33])
def test_required_totp_validates_secret_without_echoing_credentials(seed):
    with pytest.raises(ValueError) as error:
        Settings(_env_file=None, app_auth_enabled=True, app_auth_password="test-only-panel-password",
                 app_totp_required=True, app_totp_secret=seed)
    assert "test-only-panel-password" not in str(error.value)
    if seed:
        assert seed not in str(error.value)


@pytest.mark.asyncio
async def test_totp_rejects_password_only_api_access(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "tester")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("fake-password-for-tests"))
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr("A" * 32))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        for path in ("/", "/health", "/api/emails/"):
            result = await client.get(path, auth=("tester", "fake-password-for-tests"))
            assert result.status_code == 401
            assert "www-authenticate" not in result.headers
