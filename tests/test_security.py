import httpx
import pytest

from src.config import settings
from src.main import app


@pytest.fixture(autouse=True)
def no_auth(monkeypatch):
    monkeypatch.setattr(settings, "app_auth_enabled", False)


def make_client(client=("127.0.0.1", 50000)):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=client), base_url="http://localhost")


@pytest.mark.asyncio
async def test_post_without_origin_or_fetch_site_is_rejected():
    async with make_client() as client:
        response = await client.post("/api/nonexistent")
    assert response.status_code == 403
    assert response.json()["detail"] == "Cross-origin writes are not allowed"


@pytest.mark.asyncio
async def test_post_same_origin_fetch_site_passes_csrf():
    async with make_client() as client:
        response = await client.post("/api/nonexistent", headers={"sec-fetch-site": "same-origin"})
    assert response.status_code != 403


@pytest.mark.asyncio
async def test_post_matching_origin_passes_csrf():
    async with make_client() as client:
        response = await client.post("/api/nonexistent", headers={"origin": "http://localhost"})
    assert response.status_code != 403


@pytest.mark.asyncio
async def test_post_foreign_origin_is_rejected():
    async with make_client() as client:
        response = await client.post("/api/nonexistent", headers={"origin": "http://evil.example"})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_get_has_csp_header():
    async with make_client() as client:
        response = await client.get("/")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp


@pytest.mark.asyncio
async def test_mail_image_viewer_has_isolated_policy():
    async with make_client() as client:
        response = await client.get("/static/mail-image.html")
        assert response.status_code == 200
        assert '<script src="/static/mail-image.js" defer></script>' in response.text
        csp = set(response.headers["content-security-policy"].split("; "))
        assert csp == {
            "default-src 'none'",
            "script-src 'self'",
            "img-src https://*:443",
            "frame-ancestors 'self'",
            "sandbox allow-scripts",
            "base-uri 'none'",
            "form-action 'none'",
        }
        assert response.headers["x-frame-options"] == "SAMEORIGIN"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["cache-control"] == "no-store"

        for path in ("/", "/workspace", "/static/mail-image.js", "/static/mail-image.html/extra", "/health"):
            response = await client.get(path)
            csp = response.headers["content-security-policy"]
            assert "script-src 'self'" in csp
            assert "img-src 'self' data:" in csp
            assert "frame-ancestors 'none'" in csp
            assert response.headers["x-frame-options"] == "DENY"
            assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_mail_image_viewer_requires_panel_access():
    async with make_client(client=("192.0.2.1", 50000)) as client:
        response = await client.get("/static/mail-image.html")
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("auth_enabled", "expected"), [(False, 403), (True, 401)])
async def test_attachment_refresh_is_not_public(monkeypatch, auth_enabled, expected):
    monkeypatch.setattr(settings, "app_auth_enabled", auth_enabled)
    async with make_client(client=("192.0.2.1", 50000)) as client:
        response = await client.get("/api/workspace/folders/attachments/refresh",
                                    params={"path": "INBOX", "uid_validity": 1, "uid": 1})
    assert response.status_code == expected
    assert "attachment_context" not in response.text


@pytest.mark.asyncio
async def test_forwarded_for_does_not_make_remote_client_local(monkeypatch):
    monkeypatch.setattr(settings, "app_trusted_proxies", [])
    async with make_client(client=("192.0.2.1", 50000)) as client:
        response = await client.get("/", headers={"x-forwarded-for": "127.0.0.1"})
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/", "/workspace", "/mail/thread/1"])
async def test_panel_html_has_no_inline_scripts_or_handlers(path):
    import re

    async with make_client() as client:
        response = await client.get(path)
        if response.status_code == 404:
            pytest.skip(f"{path} is not served")
        html = response.text
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I)
        assert not re.search(r"<[^>]+\son[a-z]+\s*=", html, re.I)
        assert "javascript:" not in html.lower()
        for src in re.findall(r'<script[^>]*\bsrc="([^"]+)"', html, re.I):
            assert src.startswith("/static/")
            js = await client.get(src)
            assert js.status_code == 200
            assert not re.search(r"\bon(click|change|submit|input)\s*=", js.text)
