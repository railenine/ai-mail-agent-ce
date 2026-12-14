import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import httpx
import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_deployment_launch_commands_disable_uvicorn_proxy_headers():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = next(line for line in reversed(dockerfile.splitlines()) if line.startswith("CMD "))
    docker_args = json.loads(cmd.removeprefix("CMD "))
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    shell_command = compose["services"]["app"]["command"][-1]
    compose_args = shlex.split(shell_command.rsplit("&& exec ", 1)[-1])
    for args in (docker_args, compose_args):
        assert args[:4] == ["python", "-m", "uvicorn", "src.main:app"]
        assert "--no-proxy-headers" in args
        assert "--proxy-headers" not in args


def test_approved_proxy_sets_https_redirect_scheme(tmp_path):
    # StaticFiles requires this directory at import time. Keep cwd free of .env.
    (tmp_path / "static").mkdir()
    password = "synthetic-panel-password"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH") if key in os.environ}
    env.update(
        PYTHONPATH=str(ROOT),
        DATABASE_URL="sqlite+aiosqlite:///:memory:",
        IMAP_ENABLED="false",
        APP_AUTH_ENABLED="true",
        APP_AUTH_USERNAME="tester",
        APP_AUTH_PASSWORD=password,
        APP_TRUSTED_PROXIES='["127.0.0.1"]',
    )
    log_path = tmp_path / "uvicorn.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "src.main:app", "--no-proxy-headers",
             "--host", "127.0.0.1", "--port", "0", "--no-use-colors"],
            cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                output = log_path.read_text(encoding="utf-8", errors="replace")
                assert process.poll() is None, output
                address = re.search(r"Uvicorn running on http://(127\.0\.0\.1:\d+)", output)
                if address:
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(f"Uvicorn did not start: {output}")

            host = address.group(1)
            with httpx.Client(base_url=f"http://{host}", auth=("tester", password),
                              trust_env=False, follow_redirects=False) as client:
                response = client.get("/workspace/", headers={"X-Forwarded-Proto": "https"})
            assert response.status_code == 307
            assert response.headers["location"] == f"https://{host}/workspace"
        finally:
            process.kill()
            process.wait(timeout=10)
