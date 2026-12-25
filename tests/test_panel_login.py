import asyncio
import base64
import re
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import panel_login, panel_totp
from src.api.security import protect_panel
from src.config import settings
from src.db.panel_session import PanelChallenge, PanelCounter, PanelSession
from src.db.session import get_engine

ORIGIN = "https://panel.test"
HTML = {"Accept": "text/html"}
SAME = {"Origin": ORIGIN}
PASSWORD = "synthetic-owner-secret"
TARGET = "/mail/thread/42"


@pytest_asyncio.fixture
async def panel(monkeypatch, tmp_path):
    engine = get_engine("sqlite+aiosqlite:///" + (tmp_path / "panel.db").as_posix())
    async with engine.begin() as conn:
        for model in (PanelSession, PanelChallenge, PanelCounter):
            await conn.run_sync(model.__table__.create)
    sessions = async_sessionmaker(engine)
    monkeypatch.setattr(panel_login, "AsyncSessionLocal", sessions)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    monkeypatch.setattr(settings, "app_auth_username", "owner")
    monkeypatch.setattr(settings, "app_auth_password", SecretStr(PASSWORD))
    app = FastAPI()
    app.middleware("http")(protect_panel)

    @app.get("/mail/thread/{anchor}")
    async def thread(anchor: int, request: Request):
        return {"anchor": anchor, "browser": request.state.panel_cookie_authenticated}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        yield client, sessions
    await engine.dispose()


def credentials(target=TARGET):
    return {"username": "owner", "password": PASSWORD, "next": target}


@pytest.mark.asyncio
async def test_link_sign_in_logout_isolated_from_other_sessions(panel):
    client, sessions = panel
    link = await client.get(TARGET, headers=HTML)
    assert link.status_code == 303
    form = await client.get(link.headers["location"])
    assert 'value="/mail/thread/42"' in form.text
    assert 'autocomplete="current-password"' in form.text
    assert 'autocomplete="username"' in form.text
    assert 'Шаг 1 из 2' not in form.text and '>Войти</button>' in form.text
    assert "После входа откроется выбранная ветка." in form.text
    assert "www-authenticate" not in form.headers
    wrong = await client.post("/login", headers=SAME, data={**credentials(), "password": "ошибка"})
    assert wrong.status_code == 401 and 'role="alert"' in wrong.text and TARGET in wrong.text
    assert "set-cookie" not in wrong.headers
    assert 'aria-describedby="login-error"' in wrong.text and 'aria-invalid="true"' in wrong.text
    assert 'value="ошибка"' not in wrong.text
    tokens = []
    for _ in range(2):
        client.cookies.clear()
        accepted = await client.post("/login", headers=SAME, data=credentials())
        assert accepted.status_code == 303 and accepted.headers["location"] == TARGET
        cookie = accepted.headers["set-cookie"]
        assert all(field in cookie for field in ("Secure", "HttpOnly", "SameSite=lax", "Path=/"))
        tokens.append(client.cookies[panel_login.COOKIE])
        assert (await client.get(TARGET)).json() == {"anchor": 42, "browser": True}
    async with sessions() as db:
        digests = (await db.scalars(select(PanelSession.digest))).all()
    assert len(digests) == 2 and not set(tokens).intersection(digests)
    assert (await client.post("/logout", headers=SAME)).status_code == 303
    for token, status in zip(tokens, [200, 401]):
        client.cookies.set(panel_login.COOKIE, token)
        assert (await client.get(TARGET)).status_code == status


@pytest.mark.asyncio
async def test_form_rejects_cross_origin_and_limits_redirects(panel):
    client, _ = panel
    for origin in ({}, {"Origin": "https://other.test"}, {**SAME, "Sec-Fetch-Site": "cross-site"}):
        assert (await client.post("/login", headers=origin, data=credentials())).status_code == 403
        assert (await client.post("/logout", headers=origin)).status_code == 403
    assert (await client.get("/logout")).status_code == 405
    assert (await client.post("/login", headers=SAME, json=credentials())).status_code == 415
    assert (await client.post("/login", headers=SAME, data={**credentials(), "username": "u" * 8192})).status_code == 413
    for target in ("https://other.test", "//other.test", "/api/workspace/folders", "/mail/thread/42%0d%0a", "/mail/thread/2147483648"):
        response = await client.post("/login", headers=SAME, data=credentials(target))
        assert response.status_code == 303 and response.headers["location"] == "/"
    assert (await client.get("/login", params={"next": TARGET})).headers["location"] == TARGET


@pytest.mark.asyncio
async def test_expiry_rotation_and_api_challenge(panel, monkeypatch):
    client, sessions = panel
    await client.post("/login", headers=SAME, data=credentials())
    monkeypatch.setattr(settings, "app_auth_password", SecretStr("another-synthetic-password"))
    assert (await client.get(TARGET, headers=HTML)).status_code == 303
    monkeypatch.setattr(settings, "app_auth_password", SecretStr(PASSWORD))
    async with sessions.begin() as db:
        await db.execute(update(PanelSession).values(expires_at=0))
    assert (await client.get(TARGET, headers=HTML)).status_code == 303
    api = await client.get("/api/workspace/folders", headers={"Sec-Fetch-Site": "same-origin"})
    assert api.status_code == 401 and "www-authenticate" not in api.headers
    cli = await client.get("/api/workspace/folders")
    assert cli.status_code == 401 and cli.headers["www-authenticate"].startswith("Basic")


@pytest.mark.asyncio
async def test_cached_basic_does_not_override_session(panel):
    client, _ = panel
    client.auth = ("owner", "obsolete-password")
    first = await client.get(TARGET, headers=HTML, follow_redirects=True)
    assert first.url.path == "/login" and first.status_code == 200
    completed = await client.post("/login", headers=SAME, data=credentials(), follow_redirects=True)
    assert completed.url.path == TARGET and completed.json() == {"anchor": 42, "browser": True}
    client.cookies.clear()
    client.auth = ("owner", PASSWORD)
    assert (await client.get(TARGET)).json() == {"anchor": 42, "browser": False}


@pytest.mark.asyncio
async def test_logout_with_valid_cached_basic_requires_fresh_browser_login(panel):
    client, _ = panel
    client.auth = ("owner", PASSWORD)
    client.headers.update({"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "same-origin", **HTML})
    assert (await client.get(TARGET)).status_code == 303
    await client.post("/login", headers=SAME, data=credentials())
    assert (await client.get(TARGET)).json()["browser"]
    await client.post("/logout", headers=SAME)
    assert (await client.get(TARGET)).status_code == 303
    fetch = await client.get(TARGET, headers={"Accept": "*/*", "Sec-Fetch-Mode": "cors"})
    assert fetch.status_code == 401 and "www-authenticate" not in fetch.headers


@pytest.fixture
def authenticator(monkeypatch):
    # RFC 6238, Appendix B: 94287082 for SHA-1 at t=59, truncated to six digits.
    secret = base64.b32encode(b"12345678901234567890").decode()
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr(secret))
    monkeypatch.setattr(panel_login, "time", SimpleNamespace(time=lambda: 59))
    return secret


async def begin_code(client):
    response = await client.post("/login", headers=SAME, data=credentials())
    assert response.status_code == 200 and panel_login.COOKIE not in response.headers.get("set-cookie", "")
    assert 'action="/login?next=%2Fmail%2Fthread%2F42"' in response.text
    return re.search(r'name="challenge" value="([^"]+)"', response.text).group(1)


async def submit_code(client, challenge, code, target=TARGET):
    return await client.post("/login", headers=SAME, params={"next": target},
                             data={"challenge": challenge, "code": code})


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["/", TARGET])
async def test_login_steps_keep_destination_and_private_fields(panel, authenticator, target):
    client, _ = panel
    first = await client.get("/login", params={"next": target})
    assert "Шаг 1 из 2" in first.text and ">Продолжить</button>" in first.text
    assert 'name="challenge"' not in first.text and 'name="code"' not in first.text
    second = await client.post("/login", headers=SAME, data=credentials(target))
    assert "Шаг 2 из 2" in second.text and "Google Authenticator" in second.text
    assert 'autocomplete="one-time-code"' in second.text and 'inputmode="numeric"' in second.text
    assert 'name="password"' not in second.text and 'name="username"' not in second.text
    assert (">Открыть ветку</button>" if target == TARGET else ">Войти</button>") in second.text
    for response in (first, second):
        assert response.status_code == 200 and "set-cookie" not in response.headers
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert PASSWORD not in response.text and authenticator not in response.text
        assert "<script" not in response.text and "prefers-color-scheme: dark" in response.text
        assert ("выбранная ветка" in response.text) == (target == TARGET)
    restart = re.search(r'class="restart" href="([^"]+)"', second.text).group(1)
    assert f'name="next" value="{target}"' in (await client.get(restart)).text
    assert (await client.get(TARGET)).status_code == 401


@pytest.mark.asyncio
async def test_authenticator_code_is_one_use_across_challenges(panel, authenticator, monkeypatch):
    client, _ = panel
    challenges = [await begin_code(client) for _ in range(2)]
    assert (await client.get(TARGET)).status_code == 401
    replies = await asyncio.gather(*(submit_code(client, value, "287082", "/mail/thread/8") for value in challenges))
    assert sorted(reply.status_code for reply in replies) == [303, 401]
    win = next(i for i, reply in enumerate(replies) if reply.status_code == 303)
    assert replies[win].headers["location"] == TARGET
    assert (await client.get(TARGET)).status_code == 200
    spent = await submit_code(client, challenges[win], "287082", "https://other.invalid/")
    assert spent.status_code == 410 and 'name="next" value="/"' in spent.text
    monkeypatch.setattr(settings, "app_totp_secret", SecretStr("A" * 32))
    assert (await client.get(TARGET)).status_code == 401
    assert (await submit_code(client, challenges[1-win], "287082")).status_code == 410


@pytest.mark.asyncio
async def test_authenticator_quota_survives_new_password_challenges(panel, authenticator, monkeypatch):
    client, _ = panel
    for _ in range(panel_totp.MAX_ATTEMPTS):
        challenge = await begin_code(client)
        denied = await submit_code(client, challenge, "invalid", "/mail/thread/8")
        assert 'role="alert"' in denied.text and 'aria-invalid="true"' in denied.text
        assert 'value="invalid"' not in denied.text
        assert denied.status_code == 401 and f'value="{challenge}"' in denied.text
        assert 'action="/login?next=%2Fmail%2Fthread%2F42"' in denied.text
    challenge = await begin_code(client)
    limited = await submit_code(client, challenge, "287082")
    assert "Шаг 1 из 2" in limited.text and 'aria-invalid="true"' not in limited.text
    assert limited.status_code == 429 and f'name="next" value="{TARGET}"' in limited.text
    monkeypatch.setattr(panel_login, "time", SimpleNamespace(time=lambda: 360))
    expired = await submit_code(client, challenge, "287082")
    assert expired.status_code == 410 and f'name="next" value="{TARGET}"' in expired.text
    assert (await submit_code(client, await begin_code(client), "invalid")).status_code == 401
