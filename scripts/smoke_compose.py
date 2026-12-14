"""Verify PostgreSQL persistence across Docker Compose container recreation."""

import base64
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler, Request


ROOT = Path(__file__).resolve().parents[1]
HTTP = build_opener(ProxyHandler({}))


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def request(base_url, password, path, payload=None):
    credentials = base64.b64encode(f"smoke:{password}".encode()).decode()
    headers = {"Authorization": f"Basic {credentials}", "Content-Type": "application/json"}
    if payload is not None:
        headers["Origin"] = base_url
    req = Request(
        base_url + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers=headers,
    )
    with HTTP.open(req, timeout=3) as response:
        return json.load(response)


def wait_until_ready(base_url, password):
    end = time.monotonic() + 90
    while time.monotonic() < end:
        try:
            health = request(base_url, password, "/health")
        except HTTPError as exc:
            if exc.code < 500:
                raise
        except (URLError, OSError):
            pass
        else:
            if health["status"] == "healthy" and not health["monitor_running"]:
                return
            raise RuntimeError("Unexpected application health for the isolated smoke test")
        time.sleep(1)
    raise TimeoutError("The test app did not become healthy")


def main():
    password = secrets.token_hex(24)
    project = f"mail-smoke-{secrets.token_hex(6)}"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="mail-compose-") as temp:
        env_file = Path(temp) / "smoke.env"
        values = {
            "APP_AUTH_USERNAME": "smoke",
            "APP_AUTH_PASSWORD": password,
            "DATABASE_URL": "sqlite+aiosqlite:///./mailagent.db",
            "IMAP_ENABLED": "false",
            "POSTGRES_DB": "mail_smoke",
            "POSTGRES_USER": "mail_smoke",
            "POSTGRES_PASSWORD": secrets.token_hex(24),
        }
        env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
        # Do not inherit COMPOSE_FILE, profiles or application configuration.
        # Keep only the OS environment needed to launch the local Docker CLI.
        system_vars = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE",
                       "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA",
                       "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "XDG_RUNTIME_DIR"}
        env = {k: v for k, v in os.environ.items() if k.upper() in system_vars}
        env.update(values, APP_ENV_FILE=str(env_file), APP_PORT=str(port))

        def compose(*args, **kwargs):
            return subprocess.run(
                ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
                 "-p", project, "--env-file", str(env_file), *args],
                cwd=ROOT, env=env, timeout=kwargs.pop("timeout", 120), **kwargs,
            )

        compose("version", check=True)
        try:
            compose("up", "-d", "--build", "--wait", check=True, timeout=600)
            wait_until_ready(base_url, password)
            task = request(base_url, password, "/api/tasks/", {"title": f"Persistence check {project}"})
            postgres_title = compose(
                "exec", "-T", "db", "psql", "-U", "mail_smoke", "-d", "mail_smoke",
                "-At", "-c", f"SELECT title FROM tasks WHERE id = {int(task['id'])}",
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            if postgres_title != task["title"]:
                raise RuntimeError("The task was not stored in PostgreSQL")

            compose("down", check=True)  # Removes both containers, not the named volume.
            compose("up", "-d", "--wait", check=True)
            wait_until_ready(base_url, password)
            persisted = request(base_url, password, f"/api/tasks/{task['id']}")
            if persisted != task:
                raise RuntimeError("Task did not survive container recreation")
            print("PostgreSQL task survived recreation of both containers.")
        except Exception:
            compose("logs", "--tail", "80", check=False)
            raise
        finally:
            # Only the randomly named smoke project and its temporary data.
            compose("down", "--volumes", check=False)


if __name__ == "__main__":
    main()
