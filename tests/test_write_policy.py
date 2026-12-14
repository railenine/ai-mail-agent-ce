import httpx
import pytest
from fastapi import FastAPI, Request, Response

from src.api.security import protect_panel
from src.config import settings


PANEL_ORIGIN = "https://panel.test:8443"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
@pytest.mark.parametrize(
    ("headers", "expected_status"),
    [
        pytest.param({"Origin": PANEL_ORIGIN}, 204, id="matching-origin"),
        pytest.param({}, 403, id="no-origin-or-fetch-site"),
        pytest.param({"Origin": "null"}, 403, id="null-origin"),
        pytest.param({"Origin": "https://panel.test:9443"}, 403, id="different-port"),
        pytest.param({"Origin": "http://panel.test:8443"}, 403, id="different-scheme"),
        pytest.param(
            {"Origin": PANEL_ORIGIN, "Sec-Fetch-Site": "cross-site"},
            403,
            id="cross-site-overrides-matching-origin",
        ),
        pytest.param(
            {"Sec-Fetch-Site": "same-origin"},
            204,
            id="same-origin-fetch-site-without-origin",
        ),
        pytest.param({"Sec-Fetch-Site": "none"}, 204, id="user-initiated-without-origin"),
    ],
)
async def test_write_policy(monkeypatch, method, headers, expected_status):
    monkeypatch.setattr(settings, "app_auth_enabled", False)
    app = FastAPI()
    app.middleware("http")(protect_panel)
    handled_methods = []

    @app.api_route("/write-probe", methods=["PUT", "DELETE"])
    async def write_probe(request: Request):
        handled_methods.append(request.method)
        return Response(status_code=204)

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url=PANEL_ORIGIN) as client:
        response = await client.request(method, "/write-probe", headers=headers)

    assert response.status_code == expected_status
    assert handled_methods == ([method] if expected_status == 204 else [])
