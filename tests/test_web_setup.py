"""Exercise the real first-run gate with isolated sessions, synthetic folders and no mail traffic."""
import base64
import hmac
import json
from pathlib import Path
import re
import secrets
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from scripts import setup_env
from src import main
from src.api import panel_login, setup, setup_checks
from src.config import settings
from src.db import Base, get_engine
from src.mail import hermes_learning as learning
from src.mail.import_policy import read_import_policy
from src.mail.owner_work_profile import read_owner_work_profile, save_owner_work_profile
from src.mail.sync_preferences import read_sync

OWNER = dict(name="Test", email="owner@demo.test", password="Example-password-2468", two=False)
MAIL = dict(box="user@demo.test", app="synthetic-only", imapHost="imap.demo.test", imapPort=993,
            imapLogin="user@demo.test", smtpHost="smtp.demo.test", smtpPort=465)
FOLDERS = dict(folders=["INBOX", "INBOX/Sub", "Sent"], delimiter="/", draftFolder="Drafts")
SYNC = dict(folders=["INBOX/Sub"], drafts=True, reserve=10, interval=300, period="quarter")
ORIGIN = "https://localhost"


@pytest.fixture
def installation(tmp_path, monkeypatch):
    for name in type(settings).model_fields:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    settings.app_setup_key = SecretStr(secrets.token_hex(32))
    settings.app_auth_enabled = True
    settings.app_auth_username = "pending"
    settings.app_auth_password = SecretStr(secrets.token_urlsafe(32))
    settings.app_totp_secret = SecretStr("")
    settings.app_totp_required = False
    settings.imap_enabled = settings.imap_move_enabled = False
    settings.hermes_api_url = "http://hermes-mail:8642"
    settings.hermes_api_key = SecretStr("fake-key")
    settings.mail_storage_path = str(tmp_path / "mail")
    settings.app_allowed_hosts = ["localhost"]
    engine = get_engine("sqlite+aiosqlite:///" + (tmp_path / "test.db").as_posix())
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(main, "init_db", create)
    monkeypatch.setattr(main, "close_db_connection", engine.dispose)
    monkeypatch.setattr(main, "engine", engine)
    for module in (panel_login, setup, main):
        monkeypatch.setattr(module, "AsyncSessionLocal", sessions)
    for fn in ("background_checks", "delivery_worker", "archive_worker", "draft_worker", "learning_worker"):
        monkeypatch.setattr(main, fn, AsyncMock())
    monkeypatch.setattr(main.EmailMonitor, "start", AsyncMock())
    monkeypatch.setattr(setup, "check_incoming", AsyncMock(return_value=FOLDERS))
    monkeypatch.setattr(setup, "check_outgoing", AsyncMock())
    monkeypatch.setattr(setup, "check_helper", AsyncMock())
    monkeypatch.setattr(setup, "free_space", lambda: 25)
    monkeypatch.setattr(main.app.state, "wizard", None, raising=False)
    return settings.model_copy()


def browser():
    return TestClient(main.app, base_url=ORIGIN, headers={"Origin": ORIGIN}, follow_redirects=False)


def unlock(client):
    code = setup_env.installation_code(settings.app_setup_key.get_secret_value())
    assert client.post("/api/setup/unlock", json={"code": code}).status_code == 200
    return code


def test_new_web_install(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup_env, "ROOT", tmp_path)
    monkeypatch.setattr(setup_env, "installation", lambda **kw: {"APP_PORT": "8000"})
    monkeypatch.setattr("sys.argv", ["setup_env.py", "--web"])
    assert setup_env.main() == 0
    data = (tmp_path / ".env").read_text("utf-8")
    secret = next(s[14:] for s in data.splitlines() if s.startswith("APP_SETUP_KEY="))
    output = capsys.readouterr().out
    assert len(secret) == 64 and secret not in output
    assert "APP_AUTH_ENABLED=true" in data and "IMAP_ENABLED=false" in data
    assert setup_env.main() == 1
    monkeypatch.setattr("sys.argv", ["setup_env.py", "--show-code"])
    assert setup_env.main() == 0
    replay = capsys.readouterr().out
    assert secret not in replay and "Одноразовый код" in replay
    assert (tmp_path / ".env").read_text("utf-8") == data


def test_gate_and_expiry(installation, monkeypatch):
    with browser() as client:
        for path in ("/", "/login", "/workspace"):
            assert client.get(path).headers["location"] == "/setup"
        assert client.get("/setup").status_code == 200
        assert client.get("/static/setup.js").status_code == 200
        for path in ("/health", "/static/mail-workspace.js", "/api/workspace/capabilities", "/docs"):
            assert client.get(path).json()["setup_required"]
        assert client.post("/api/setup/mail", json=MAIL).status_code == 410
        assert client.post("/api/setup/unlock", json={"code":"bad"}, headers={"origin":"https://other.test"}).status_code == 403
        assert client.post("/api/setup/unlock", json={"code":"bad"}).status_code == 400
        past = time.time() - 8000
        with monkeypatch.context() as m:
            m.setattr(setup_env.time, "time", lambda: past)
            expired = setup_env.installation_code(settings.app_setup_key.get_secret_value())
        assert "истёк" in client.post("/api/setup/unlock", json={"code":expired}).json()["detail"]
        unlock(client)
        assert client.post("/api/setup/finish", json={"owner":dict(OWNER, password="x")}).status_code == 400
        assert client.post("/api/setup/finish", json={"owner":dict(OWNER, email="имя@demo.test")}).status_code == 400
        assert client.post("/api/setup/finish", json={"owner":dict(OWNER, two=True)}).status_code == 400
        assert client.post("/api/setup/finish", json={"owner":OWNER, "mail":MAIL}).status_code == 400
        assert client.post("/api/setup/finish", json={"owner":OWNER, "hermes":{}}).status_code == 400
        assert not main.app.state.wizard.owner


@pytest.mark.parametrize("changes", [
    {"imapHost":"999.999.999.999"}, {"smtpHost":"fe80::1%1"},
    {"imapHost":"inbox@example.test"}, {"smtpHost":"https://broken.test"},
    {"smtpTLS":"STARTTLS"}, {"smtpPort":587}, {"imapPort":0}, {"same":False},
])
def test_bad_credentials_do_not_connect(installation, changes):
    with browser() as client:
        unlock(client)
        reply = client.post("/api/setup/mail", json={**MAIL, **changes})
        assert reply.status_code == 400 and MAIL["app"] not in reply.text
        setup.check_incoming.assert_not_called()
        setup.check_outgoing.assert_not_called()


def test_code_spent_on_unlock_even_after_restart(installation):
    with browser() as client:
        code = unlock(client)
        assert client.get("/api/setup/status").json()["unlocked"]
        replay = client.post("/api/setup/unlock", json={"code":code})
        assert replay.status_code == 400 and "уже использован" in replay.json()["detail"]
        assert client.get("/api/setup/status").json()["unlocked"]
    with browser() as client:
        assert "unlocked" not in client.get("/api/setup/status").json()
        assert client.post("/api/setup/unlock", json={"code":code}).status_code == 400
        unlock(client)


def test_finish_and_restart(installation):
    with browser() as client:
        code = unlock(client)
        setup.check_outgoing.side_effect = [OSError("sensitive"), None]
        reply = client.post("/api/setup/mail", json=MAIL)
        assert reply.json()["smtp"] == "bad" and reply.json()["imap"] == "ok" and "sensitive" not in reply.text
        assert client.post("/api/setup/mail", json=dict(MAIL, only="smtp")).json()["smtp"] == "ok"
        setup.check_incoming.assert_awaited_once()
        assert client.post("/api/setup/hermes", json={}).status_code == 200
        data = dict(owner=OWNER, mail=MAIL, sync=SYNC, hermes=dict(archive=True))
        for change in (dict(mail=dict(MAIL, box="other@demo.test")), dict(mail=dict(MAIL, app="other")),
                       dict(sync=dict(SYNC, folders=[], drafts=False)), dict(sync=dict(SYNC, folders=["bad"]))):
            assert client.post("/api/setup/finish", json={**data, **change}).status_code == 400
        reply = client.post("/api/setup/finish", json=data)
        assert reply.status_code == 200 and OWNER["password"] not in reply.text
        assert "HttpOnly" in reply.headers["set-cookie"]
        assert client.get("/").status_code == 200
        assert client.get("/setup").headers["location"] == "/"
        assert client.post("/api/setup/unlock", json={"code":code}).status_code != 200
        assert client.post("/api/setup/finish", json=data).status_code != 200
        assert read_sync(settings.mail_storage_path).interval_seconds == 300
        assert read_sync(settings.mail_storage_path).reserve_gb == 10
        assert read_import_policy(settings.mail_storage_path).folders == ["INBOX/Sub"]
        assert learning.read_mode().scope == "archive"
        assert OWNER["password"] not in (Path(settings.mail_storage_path) / ".community-owner.json").read_text()
        assert settings.imap_enabled and settings.smtp_host == MAIL["smtpHost"]
        main.archive_worker.assert_called_once()
    for name in type(settings).model_fields:
        setattr(settings, name, getattr(installation, name))
    with browser() as client:
        assert client.get("/", headers={"accept":"text/html"}).headers["location"] == "/login"
        assert client.post("/api/setup/unlock", json={"code":code}).status_code == 401
        auth = dict(username=OWNER["email"], password=OWNER["password"], next="/")
        assert client.post("/login", data={**auth, "password":"wrong"}).status_code == 401
        assert client.post("/login", data=auth).status_code == 303
        assert client.get("/").status_code == 200
        assert learning.read_mode().scope == "archive"


def test_skip_then_attach_only_drafts(installation):
    with browser() as client:
        unlock(client)
        assert client.post("/api/setup/finish", json={"owner":OWNER}).status_code == 200
        check_path = "/api/workspace/settings/sync/check"
        disabled = client.post(check_path).json()
        assert disabled["state"] == "skipped" and disabled["reason"] == "imap_disabled"
        assert "Подключить почту" in client.get("/").text
        assert client.get("/api/setup/status").json()["mode"] == "mail"
        assert not settings.hermes_api_url and not settings.imap_enabled
        assert client.post("/api/setup/hermes?part=hermes", json={}).status_code == 200
        assert client.post("/api/setup/finish?part=hermes", json={"hermes":{"archive":True}}).status_code == 200
        assert settings.hermes_api_url == installation.hermes_api_url
        boundary = learning.read_mode().since
        incoming = dict(MAIL, receiveOnly=True, same=False)
        assert client.post("/api/setup/mail", json=incoming).json()["smtp"] == "skip"
        assert client.post("/api/setup/finish", json={"mail":incoming}).status_code == 200
        assert learning.read_mode().since == boundary
        setup.check_outgoing.assert_not_called()
        assert client.get("/api/setup/status").json()["mode"] == "sync"
        assert client.get(check_path + "/" + disabled["id"]).status_code == 404
        assert client.post(check_path).json()["reason"] == "sync_disabled"
        main.archive_worker.assert_not_called()
        assert client.post("/api/setup/finish", json={"sync":dict(SYNC,folders=[])}).status_code == 200
        assert read_import_policy(settings.mail_storage_path).folders == []
        assert client.get("/api/setup/status?part=smtp").json()["mode"] == "smtp"
        changed = dict(MAIL, app="other-synthetic-password")
        assert client.post("/api/setup/mail?part=smtp", json=changed).json()["smtp"] == "ok"
        assert client.post("/api/setup/finish?part=smtp", json={"mail": changed}).status_code == 400
        assert settings.imap_password == MAIL["app"]
        assert not settings.smtp_host
        assert client.post("/api/setup/mail?part=smtp", json=MAIL).json()["smtp"] == "ok"
        assert client.post("/api/setup/finish?part=smtp", json={"mail":MAIL}).status_code == 200
        assert settings.smtp_host == MAIL["smtpHost"]
        main.archive_worker.assert_called_once()
        assert main.archive_worker.call_args.kwargs["checks"] is main.app.state.sync_checks


@pytest.mark.parametrize("bio", ["", "Brief", "New preference"])
def test_attach_hermes_preserves_existing_profile(installation, bio):
    with browser() as client:
        unlock(client)
        assert client.post("/api/setup/finish", json={"owner": OWNER}).status_code == 200
        existing = dict(name="Preferred", role="Editor", duties=["Planning"], preferences=["Brief"])
        save_owner_work_profile(json.dumps(existing).encode())
        assert client.post("/api/setup/hermes?part=hermes", json={}).status_code == 200
        response = client.post("/api/setup/finish?part=hermes", json={"hermes": {"bio": bio}})
        assert response.status_code == 200
        if bio == "New preference":
            existing["preferences"].append(bio)
        assert read_owner_work_profile(strict=True) == existing


def test_totp(installation):
    with browser() as client:
        unlock(client)
        enrollment = client.post("/api/setup/totp", json={}).json()
        assert enrollment["qr"].startswith("data:image/svg+xml;base64,")
        assert client.post("/api/setup/verify", json={"code":"123"}).status_code == 400
        mac = hmac.digest(base64.b32decode(enrollment["secret"]), (int(time.time())//30).to_bytes(8,"big"), "sha1")
        offset = mac[-1] & 15
        value = (int.from_bytes(mac[offset:offset+4], "big") & 0x7fffffff) % 1000000
        assert client.post("/api/setup/verify", json={"code":f"{value:06}"}).status_code == 200
        assert client.post("/api/setup/finish", json={"owner":dict(OWNER, two=True)}).status_code == 200
        assert settings.panel_totp_enabled
        client.post("/logout")
        auth = dict(username=OWNER["email"], password=OWNER["password"], next="/")
        challenge = re.search(r'name="challenge" value="([^"]+)"', client.post("/login", data=auth).text)
        assert challenge
        reused = client.post("/login", data={"challenge":challenge[1], "code":f"{value:06}"})
        assert reused.status_code == 401


def test_totp_counter_failure_does_not_activate_owner(installation, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    with browser() as client:
        unlock(client)
        client.post("/api/setup/totp", json={})
        monkeypatch.setattr(setup.panel_totp, "matching_step", lambda *args: 100)
        assert client.post("/api/setup/verify", json={"code":"000000"}).status_code == 200
        with monkeypatch.context() as failed:
            failed.setattr(setup.panel_totp, "record_enrollment", AsyncMock(side_effect=SQLAlchemyError()))
            assert client.post("/api/setup/finish", json={"owner":dict(OWNER, two=True)}).status_code == 503
        assert not main.app.state.wizard.owner
        assert not (Path(settings.mail_storage_path) / ".community-owner.json").exists()
        assert client.post("/api/setup/finish", json={"owner":dict(OWNER, two=True)}).status_code == 200
