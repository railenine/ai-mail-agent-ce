"""First-run checks use only generated fixtures, never the checkout's .env."""

import base64
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

from dotenv import dotenv_values
import pytest

from scripts import setup_env as setup, smoke_compose
from src.api.panel_totp import matching_step
from src.config import Settings


PANEL = " two words # 'quoted' $PASSWORD "
IMAP = " app $WHATEVER 'two' # "
SMTP = r"one\two\\three" + "\\"
MINIMAL = ["1", "", "", "", "", "", "", "1"]
COMPLETE = [
    "1", "8123", "да", "mail.example.test", "172.20.0.1",
    "owner@example.test", "нет",
    "да", "imap.example.test", "993", "person@example.test", "нет",
    "да", "smtp.example.test", "465", "smtp-account", "нет", "cram-md5",
    "sender@example.test", "server", "Исходящие/Мои письма",
    "нет", "1",
]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.lower() in Settings.model_fields or key.startswith(("APP_", "COMPOSE_")):
            monkeypatch.delenv(key)
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["setup_env.py"])


def enter(monkeypatch, answers, hidden=(PANEL, PANEL)):
    fields = iter(answers)
    secrets = iter(hidden)
    monkeypatch.setattr("builtins.input", lambda label: next(fields))
    monkeypatch.setattr(setup.getpass, "getpass", lambda label: next(secrets))
    status = setup.main()
    assert list(fields) == [] and list(secrets) == []
    return status


def test_docker_launcher_contract(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["setup_env.py", "--docker-install"])
    # No SQLite selection. Enter at the confirmation must never signal success.
    assert enter(monkeypatch, [*MINIMAL[1:-1], ""]) == 2
    assert not list(tmp_path.iterdir())
    assert enter(monkeypatch, ["8844", *MINIMAL[2:]]) == 0
    path = tmp_path / ".env"
    original = path.read_bytes()
    cfg = dotenv_values(path)
    assert cfg["APP_PORT"] == "8844" and cfg["DATABASE_USE_POSTGRES"] == "true"
    assert cfg["COMPOSE_PROJECT_NAME"].startswith("mail-") and cfg["IMAP_ENABLED"] == "false"
    assert enter(monkeypatch, [], []) == 1
    assert path.read_bytes() == original
    output = capsys.readouterr()
    assert PANEL not in output.out + output.err and "запустит панель" in output.out


def test_local_sqlite_access_and_no_network(tmp_path, monkeypatch, capsys):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("unexpected DNS"))
    monkeypatch.setattr(socket, "create_connection", lambda *a: pytest.fail("unexpected connection"))
    assert enter(monkeypatch, ["2", "8812", *MINIMAL[2:]]) == 0
    target = tmp_path / ".env"
    settings = Settings(_env_file=target)
    assert settings.app_auth_enabled and settings.app_auth_password.get_secret_value() == PANEL
    assert settings.app_allowed_hosts == ["127.0.0.1", "localhost"] and settings.app_trusted_proxies == []
    assert not settings.database_use_postgres and settings.database_dsn.drivername == "sqlite+aiosqlite"
    assert not settings.imap_enabled and not settings.imap_move_enabled and not settings.smtp_password
    assert not settings.mail_sync_on_start and not settings.hermes_background_learning_enabled
    assert not settings.panel_totp_enabled
    assert "HERMES_API_KEY" not in dotenv_values(target)
    assert len(settings.secret_key) >= 32 and settings.secret_key != PANEL
    output = capsys.readouterr()
    assert "--port 8812" in output.out and "http://127.0.0.1:8812/" in output.out
    assert PANEL not in output.out + output.err and settings.secret_key not in output.out + output.err
    assert list(tmp_path.iterdir()) == [target]
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_fresh_sqlite_boot_and_sign_in(tmp_path, monkeypatch):
    """Run the actual app against the new file without inheriting the test runner's Settings."""
    assert enter(monkeypatch, ["2", *MINIMAL[1:]]) == 0
    (tmp_path / "static").mkdir()
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP") if k in os.environ}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    script = """
import sys
from fastapi.testclient import TestClient
from src.main import app
with TestClient(app, base_url="https://localhost") as client:
    assert client.get("/health").status_code == 401
    response = client.post("/login", headers={"Origin": "https://localhost"},
                           data={"username": "admin", "password": sys.stdin.read(), "next": "/"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert client.get("/").status_code == 200
    status = client.get("/health").json()
    from src import __version__
    assert status["version"] == __version__
    assert not status["monitor_running"] and not status["imap_connected"]
"""
    subprocess.run([sys.executable, "-B", "-c", script], input=PANEL, env=env, cwd=tmp_path,
                   check=True, text=True, timeout=30)
    assert (tmp_path / "mailagent.db").is_file()


def test_full_setup_reads_back_in_application(tmp_path, monkeypatch, capsys):
    assert enter(monkeypatch, COMPLETE, [PANEL, PANEL, IMAP, SMTP]) == 0
    cfg = Settings(_env_file=tmp_path / ".env")
    assert cfg.database_use_postgres and cfg.database_dsn.host == "db"
    assert cfg.database_dsn.password and len(cfg.database_dsn.password) >= 32
    assert cfg.imap_enabled and cfg.mail_sync_on_start and not cfg.imap_move_enabled
    assert cfg.imap_password == IMAP and cfg.smtp_password == SMTP
    assert cfg.smtp_port == 465 and cfg.smtp_auth_method == "cram-md5"
    assert cfg.smtp_from_address == "sender@example.test" and cfg.smtp_sent_copy_mode == "server"
    assert cfg.smtp_sent_folder == "Исходящие/Мои письма"
    assert cfg.app_allowed_hosts[-1] == "mail.example.test" and cfg.app_trusted_proxies == ["172.20.0.1"]
    output = capsys.readouterr()
    project = dotenv_values(tmp_path / ".env")["COMPOSE_PROJECT_NAME"]
    assert f"docker compose -p {project} up" in output.out
    assert f"MAIL_HERMES_NETWORK={project}_hermes" in output.out
    secrets = (IMAP, SMTP, PANEL, cfg.secret_key, cfg.database_dsn.password)
    assert len(set(secrets)) == len(secrets)
    for value in secrets:
        assert value not in output.out + output.err


def test_retry_invalid_entries_and_optional_features(tmp_path, monkeypatch, capsys):
    answers = [
        "?", "", "65536", "", "", "bad:name", "owner", "",
        "yes", "https://imap.example.test", "imap.example.test", "0", "", "me@example.test", "yes",
        "yes", "smtp.example.test", "", "", "yes", "", "", "", "",
        "yes", "1",
    ]
    assert enter(monkeypatch, answers, ["tiny", PANEL, "wrong", PANEL, PANEL, PANEL, IMAP]) == 0
    cfg = Settings(_env_file=tmp_path / ".env")
    assert cfg.imap_port == 993 and cfg.imap_move_enabled and cfg.smtp_port == 587
    assert cfg.smtp_password == IMAP and cfg.smtp_user == cfg.imap_user
    assert cfg.smtp_from_address == "me@example.test" and cfg.smtp_auth_method == "auto"
    assert cfg.smtp_sent_copy_mode == "append" and cfg.smtp_sent_folder == ""
    assert cfg.hermes_background_learning_enabled
    output = capsys.readouterr()
    for secret in ("tiny", "wrong", PANEL, IMAP):
        assert secret not in output.out + output.err


def test_totp_requires_a_verified_code_before_activation(tmp_path, monkeypatch, capsys):
    # RFC 6238 SHA-1 vector at 59 seconds, truncated to six digits.
    key = base64.b32encode(b"12345678901234567890").decode()
    monkeypatch.setattr(setup.time, "time", lambda: 59)
    answers = [*MINIMAL[:4], "yes", *MINIMAL[5:]]
    assert enter(monkeypatch, answers, [PANEL, PANEL, "bad", key, "123456", key, "287082"]) == 0
    cfg = Settings(_env_file=tmp_path / ".env")
    assert cfg.app_totp_required and cfg.app_totp_secret.get_secret_value() == key
    assert matching_step(base64.b32decode(key), "287082", 59) == 1
    output = capsys.readouterr()
    assert key not in output.out + output.err and "287082" not in output.out + output.err


@pytest.mark.parametrize("existing", [".env", "mailagent.db", "mail-storage", "mailagent.db-wal"])
def test_existing_install_refused_before_any_prompt(tmp_path, monkeypatch, existing):
    original = tmp_path / existing
    original.write_bytes(b"untouched")
    assert enter(monkeypatch, [], []) == 1
    assert original.read_bytes() == b"untouched" and list(tmp_path.iterdir()) == [original]


def test_external_config_and_removed_force_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_ENV_FILE", "other.env")
    assert enter(monkeypatch, [], []) == 1
    monkeypatch.setattr(sys, "argv", ["setup_env.py", "--force"])
    with pytest.raises(SystemExit) as result:
        setup.main()
    assert result.value.code == 2 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("key", ["COMPOSE_FILE", "COMPOSE_PROJECT_NAME"])
def test_existing_compose_overrides_block_new_install(monkeypatch, tmp_path, key):
    monkeypatch.setenv(key, "existing")
    assert enter(monkeypatch, ["1"], []) == 1
    assert not list(tmp_path.iterdir())


def test_no_overwrite_on_race_or_dangling_symlink(tmp_path, monkeypatch):
    target = tmp_path / ".env"
    if os.name == "posix":
        target.symlink_to(tmp_path / "absent")
        assert enter(monkeypatch, [], []) == 1
        assert target.is_symlink() and not target.exists()
        target.unlink()
    method = "rename" if os.name == "nt" else "link"
    publish = getattr(os, method)

    def collision(src, dest):
        target.write_bytes(b"other setup")
        publish(src, dest)

    monkeypatch.setattr(os, method, collision)
    assert enter(monkeypatch, MINIMAL) == 1
    assert target.read_bytes() == b"other setup" and list(tmp_path.iterdir()) == [target]


def test_cancel_restart_and_io_failure(tmp_path, monkeypatch):
    assert enter(monkeypatch, [*MINIMAL[:-1], "2", *MINIMAL[:-1], ""], [PANEL] * 4) == 0
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(setup.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError()))
    assert enter(monkeypatch, MINIMAL) == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bad", ["x\nDEBUG=true", "x\r", "\0", "$" + "{VAR}", r"$USER\name"])
def test_incompatible_values_rejected_without_printing(bad):
    with pytest.raises(ValueError) as error:
        setup.quoted(bad)
    assert bad not in str(error.value)


def docker_env():
    return {k: v for k, v in os.environ.items() if k.upper() in
            {"PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR", "PROGRAMFILES",
             "PROGRAMFILES(X86)", "PROGRAMW6432", "PATHEXT", "TEMP", "TMP", "TMPDIR"}}


@pytest.mark.skipif(os.environ.get("TEST_SETUP_COMPOSE") != "1", reason="requires Compose CLI on the test host")
def test_real_compose_interpolation(tmp_path, monkeypatch):
    first, second = tmp_path / "first" / "mail", tmp_path / "second" / "mail"
    for root in (first, second):
        root.mkdir(parents=True)
        monkeypatch.setattr(setup, "ROOT", root)
        assert enter(monkeypatch, COMPLETE, [PANEL, PANEL, IMAP, SMTP]) == 0
        shutil.copyfile(Path(__file__).resolve().parents[1] / "docker-compose.yml", root / "compose.yaml")
    env = docker_env()

    def compose(*args, root=first):
        return subprocess.run(["docker", "compose", "-f", "compose.yaml", "config", *args],
                              env=env, cwd=root, check=True, timeout=30, capture_output=True,
                              encoding="utf-8").stdout

    values = dotenv_values(first / ".env")
    parsed = dict(line.split("=", 1) for line in compose("--environment").splitlines() if "=" in line)
    for key, value in values.items():
        assert parsed[key] == value
    model = json.loads(compose("--format", "json"))
    other = json.loads(compose("--format", "json", root=second))
    assert model["name"] == values["COMPOSE_PROJECT_NAME"] != other["name"]
    assert model["networks"]["hermes"]["name"] == model["name"] + "_hermes"
    for key in ("postgres_data", "mail_archive"):
        assert model["volumes"][key]["name"] != other["volumes"][key]["name"]
    app = model["services"]["app"]
    assert app["ports"][0]["host_ip"] == "127.0.0.1" and str(app["ports"][0]["published"]) == "8123"
    for key in ("APP_AUTH_PASSWORD", "IMAP_PASSWORD", "SMTP_PASSWORD", "SMTP_SENT_FOLDER", "POSTGRES_PASSWORD"):
        # Compose may double literal dollars when serializing the resolved model.
        assert app["environment"][key] in (values[key], values[key].replace("$", "$$"))


@pytest.mark.skipif(os.environ.get("TEST_SETUP_DOCKER") != "1", reason="requires disposable Docker runner")
def test_fresh_compose_boot(tmp_path, monkeypatch):
    """Only on a disposable runner. No real mailbox, existing volumes or inherited Compose options."""
    port = smoke_compose.free_port()
    assert enter(monkeypatch, ["1", str(port), "", "smoke", *MINIMAL[4:]]) == 0
    config = tmp_path / ".env"
    project = dotenv_values(config)["COMPOSE_PROJECT_NAME"]
    root = Path(__file__).resolve().parents[1]
    env = docker_env()
    env["APP_ENV_FILE"] = str(config)
    command = ["docker", "compose", "-p", project, "--env-file", str(config), "-f", str(root / "docker-compose.yml")]
    try:
        subprocess.run([*command, "up", "-d", "--build", "--wait", "--wait-timeout", "90"],
                       env=env, cwd=tmp_path, check=True, timeout=240)
        smoke_compose.wait_until_ready(f"http://127.0.0.1:{port}", PANEL)
        # Exercise the PostgreSQL JSON filename query, not just the SQLite
        # implementation. Only the disposable project sees this transaction.
        probe = """
import asyncio
from datetime import UTC, datetime
from sqlalchemy.ext.asyncio import async_sessionmaker
from src.api.document_research import _find
from src.db import Email, get_engine

async def check():
    engine = get_engine()
    assert engine.dialect.name == "postgresql"
    try:
        async with async_sessionmaker(engine)() as db:
            row = Email(subject="Receipt", sender="demo@example.test", message_id="<test@example.test>",
                        body_text="See document", received_at=datetime.now(UTC), raw_archive_path="fixture/1.eml",
                        attachments_metadata=[{"filename": "Shipment-8427.csv", "is_attachment": True}])
            db.add(row)
            await db.flush()
            uid = row.id
            matches = await _find(db, ["shipment-8427"], set(), 4, set())
            assert [message["id"] for message, _, _ in matches] == [uid]
    finally:
        await engine.dispose()

asyncio.run(check())
"""
        subprocess.run([*command, "exec", "-T", "app", "python", "-c", probe],
                       env=env, cwd=tmp_path, check=True, timeout=30)
    finally:
        subprocess.run([*command, "down", "--volumes"], env=env, cwd=tmp_path, timeout=60, check=True)
