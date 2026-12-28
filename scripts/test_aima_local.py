"""Generated profile works on a real TLS socket with the panel's HTTP middleware."""
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import stat
from types import SimpleNamespace

import httpx
import pytest

from aima_local import create_profile
from src.api.local_https import local_https
from src.main import app
from src.config import settings

pytestmark = pytest.mark.asyncio


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def opts(root, port):
    return SimpleNamespace(app_aima_tls_dir=str(root / "tls"), app_aima_tls_port=port,
                           app_aima_tls_container=False, app_auth_enabled=True, debug=False)


async def test_loopback_profile(tmp_path, monkeypatch):
    openssl = os.environ.get("TEST_OPENSSL") or shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL executable required for local identity test")
    root, port = tmp_path / "private", free_port()
    profile = create_profile(root, port, openssl)
    data = json.loads(profile.read_text(encoding="utf-8"))
    assert set(data) == {"origin", "ca_pem", "format"} and data["format"] == "community.local.v1"
    assert data["origin"] == f"https://127.0.0.1:{port}"
    assert "PRIVATE KEY" not in profile.read_text() and not list(root.rglob("issuer.key"))
    if os.name != "nt":
        assert stat.S_IMODE((root / "tls/server.key").stat().st_mode) == 0o600
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
    spec = json.loads((root / "compose.aima.yaml").read_text())["services"]["app"]
    assert spec["ports"] == [f"127.0.0.1:{port}:18443"]
    assert spec["volumes"][0]["read_only"] is True
    with pytest.raises(FileExistsError):
        create_profile(root, port, openssl)
    monkeypatch.setattr(settings, "app_auth_enabled", True)
    trusted = ssl.create_default_context(cadata=data["ca_pem"])
    params = dict(base_url=data["origin"], trust_env=False, timeout=4)
    async with local_https(app, opts(root, port)):
        async with httpx.AsyncClient(verify=trusted, **params) as c:
            assert (await c.get("/login")).status_code == 200
            assert (await c.get("/login", headers={"Host":"localhost"})).status_code == 400
            assert (await c.get("/api/workspace/devices")).status_code == 401
            assert (await c.post("/login", headers={"Origin":"http://127.0.0.1"})).status_code == 403
            assert (await c.post("/login", headers={"Origin":data["origin"]})).status_code == 415
        async with httpx.AsyncClient(**params) as c:
            with pytest.raises(httpx.ConnectError):
                await c.get("/login")
        with pytest.raises(OSError):
            async with local_https(app, opts(root, port)):
                pytest.fail("Another socket already owns this port")
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


async def test_disabled_and_invalid_config(tmp_path):
    async with local_https(app, SimpleNamespace(app_aima_tls_dir="")):
        pass
    for field in ("app_aima_tls_container", "debug", "app_auth_enabled"):
        config = opts(tmp_path, 18443)
        setattr(config, field, not getattr(config, field))
        with pytest.raises(RuntimeError):
            async with local_https(app, config):
                pytest.fail("Invalid configuration")
    with pytest.raises(FileNotFoundError):
        async with local_https(app, opts(tmp_path, 18443)):
            pytest.fail("Missing TLS material")
    with pytest.raises(ValueError):
        create_profile(tmp_path / "bad", 0)
    with pytest.raises(ValueError):
        create_profile(Path(__file__).parent / "private", 18443)
