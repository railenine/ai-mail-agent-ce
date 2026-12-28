"""Owner-only, independent revocation across existing and API4 logins."""
from datetime import datetime
import re

import httpx
import pytest
from sqlalchemy import select, update
from starlette.requests import Request

from src.api import panel_login
from src.db.panel_session import PanelSession
from src.main import app, mail_events, workspace_events
from test_panel_login import (PASSWORD, SAME, authenticator, begin_code, credentials,
                              panel, submit_code)  # noqa: F401

API = "/api/workspace/devices"
COOKIE = panel_login.COOKIE


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://localhost",
                             headers={"Origin": "https://localhost"})


async def test_devices(panel):
    _, sessions = panel
    async with client() as web, client() as native, client() as other:
        assert (await web.get(API)).status_code == 401
        assert (await web.get(API, auth=("owner", PASSWORD))).status_code == 403
        for c, name in [(web, "browser"), (native, "aima"), (other, "spoofed")]:
            result = await c.post("/login", data=credentials(), headers={"X-Community-Client": name})
            assert result.status_code == 303
        response = await web.get(API)
        items = response.json()["items"]
        assert len(items) == 3 and sum(i["current"] for i in items) == 1
        assert "no-store" in response.headers["cache-control"]
        async with sessions() as db:
            keys = (await db.scalars(select(PanelSession.digest))).all()
            assert all(key not in response.text for key in keys)
        for c in web, native, other:
            assert c.cookies[COOKIE] not in response.text
        for item in items:
            assert set(item) == {"id", "client", "current", "created_at", "expires_at"}
            assert re.fullmatch("[0-9a-f]{32}", item["id"])
            start, end = [datetime.fromisoformat(item[k].replace("Z", "+00:00")) for k in ("created_at", "expires_at")]
            assert (end - start).total_seconds() == panel_login.LIFETIME
        [current] = [i for i in items if i["current"]]
        [target] = [i for i in items if i["client"] == "aima"]
        assert current["client"] == "browser" and not target["current"]
        assert dict(target, current=True) in (await native.get(API)).json()["items"]
        assert (await web.delete(API + "/" + current["id"])).status_code == 409
        assert (await web.delete(API + "/invalid")).status_code == 422
        url = API + "/" + target["id"]
        assert (await web.delete(url, headers={"Origin": "https://wrong.test"})).status_code == 403
        assert (await native.get(API)).status_code == 200
        assert (await web.delete(url)).status_code == 204
        assert (await web.delete(url)).status_code == 404
        assert (await native.get(API)).status_code == 401
        assert (await other.get(API)).status_code == 200
        assert len((await web.get(API)).json()["items"]) == 2
        async with sessions.begin() as db:
            await db.execute(update(PanelSession).where(
                PanelSession.digest == panel_login.digest(other.cookies[COOKIE])).values(expires_at=0))
        assert (await web.get(API)).json()["items"] == [current]


async def test_relogin_logout_and_second_factor(panel, authenticator):
    login, _ = panel
    login.headers["X-Community-Client"] = "aima"
    challenge = await begin_code(login)
    async with client() as c:
        assert (await c.get(API)).status_code == 401
        assert (await submit_code(login, challenge, "287082")).status_code == 303
        c.cookies.set(COOKIE, login.cookies[COOKIE])
        [item] = (await c.get(API)).json()["items"]
        assert item["current"] and item["client"] == "aima"
        assert (await login.post("/logout", headers=SAME)).status_code == 303
        assert (await c.get(API)).status_code == 401


async def test_replace_native_and_close_active_event_stream(panel):
    async with client() as session:
        await session.post("/login", data=credentials(), headers={"X-Community-Client": "aima"})
        assert (await session.get(API)).json()["items"][0]["client"] == "aima"
        request = Request({"type": "http", "headers": [
            (b"cookie", (COOKIE + "=" + session.cookies[COOKIE]).encode())]})
        request.state.panel_cookie_authenticated = True
        events = (await workspace_events(request)).body_iterator
        assert "sync" in await anext(events)
        await session.post("/login", data=credentials())
        [item] = (await session.get(API)).json()["items"]
        assert item["current"] and item["client"] == "browser"
        mail_events.changed()
        with pytest.raises(StopAsyncIteration):
            await anext(events)
