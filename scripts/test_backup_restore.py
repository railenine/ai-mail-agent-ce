"""Fresh, separate Docker projects only. No settings from the checkout are read."""
import hashlib
import json
import os
import secrets
import shutil
import socket
from types import SimpleNamespace

import pytest

import backup_restore as restore
import community_updater as updater
import server_control as control
import setup_env


def make_source(path, **extra):
    path.mkdir()
    values = dict(setup_env.docker_settings(), APP_AUTH_ENABLED="true", APP_AUTH_USERNAME="reader",
                  APP_AUTH_PASSWORD=secrets.token_urlsafe(32), SECRET_KEY=secrets.token_urlsafe(32), DEBUG="false",
                  IMAP_ENABLED="false", SMTP_HOST="", SMTP_USER="", SMTP_PASSWORD="", APP_PORT="8200",
                  APP_ALLOWED_HOSTS=json.dumps(["localhost", "portal.example.test"]),
                  APP_TRUSTED_PROXIES=json.dumps(["127.0.0.2"]))
    values.update(extra)
    setup_env.save_new(path, values)
    updater.save(path / "manifest.json", {"id": secrets.token_hex(16), "version": "0.15.0"})
    return values


def test_rekey_docker_keep_login_and_bind_to_loopback(tmp_path):
    source = tmp_path / "source"
    owner = setup_env.web_settings({})
    values = make_source(source, **owner)
    original = (source / ".env").read_bytes()
    restored = restore._configuration(source, 9300)
    assert (source / ".env").read_bytes() == original
    assert restored["POSTGRES_PASSWORD"] != values["POSTGRES_PASSWORD"]
    assert restored["COMPOSE_PROJECT_NAME"] != values["COMPOSE_PROJECT_NAME"]
    assert restored["APP_SETUP_KEY"] == owner["APP_SETUP_KEY"]
    assert restored["APP_AUTH_PASSWORD"] == owner["APP_AUTH_PASSWORD"]
    assert restored["APP_PORT"] == "9300"
    assert json.loads(restored["APP_ALLOWED_HOSTS"]) == ["127.0.0.1", "localhost"]
    assert json.loads(restored["APP_TRUSTED_PROXIES"]) == []


@pytest.mark.parametrize("name", ["PYTHONPATH", "PGOPTIONS", "PATH", "DOCKER_HOST", "COMPOSE_FILE",
                                  "APP_ENV_FILE", "MAIL_STORAGE_PATH", "LD_PRELOAD", "DEBUG"])
def test_no_arbitrary_environment(tmp_path, name):
    make_source(tmp_path / "backup", **{name: "value"})
    with pytest.raises(updater.Stop, match=restore.SETTINGS):
        restore._configuration(tmp_path / "backup", 9000)


def change_env(source, **changes):
    path = source / ".env"
    lines = [line for line in path.read_text("utf8").splitlines() if line.partition("=")[0] not in changes]
    lines.extend(f"{key}={value}" for key, value in changes.items())
    path.write_text("\n".join(lines) + "\n", encoding="utf8")


@pytest.mark.parametrize("aliases", ["[]", '["alias@example.org", "sender@example.org"]'])
def test_documented_manual_settings_are_portable(tmp_path, aliases):
    source = tmp_path / "source"
    make_source(source)
    change_env(source, SMTP_SELF_ADDRESSES=aliases, SMTP_PASSWORD="'replace-with-smtp-app-password'",
               IMAP_PASSWORD="'replace-with-imap-app-password'",
               APP_ALLOWED_HOSTS='["127.0.0.1","localhost","mail.example.org"]',
               APP_TRUSTED_PROXIES='["172.20.0.1"]')
    original = (source / ".env").read_bytes()
    checked = restore.validate_settings(source)
    assert checked["SMTP_PASSWORD"] == "replace-with-smtp-app-password"
    assert checked["IMAP_PASSWORD"] == "replace-with-imap-app-password"
    assert checked["SMTP_SELF_ADDRESSES"] == aliases
    assert json.loads(checked["APP_TRUSTED_PROXIES"]) == ["172.20.0.1"]
    values = restore._configuration(source, 9100)
    assert json.loads(values["APP_ALLOWED_HOSTS"]) == ["127.0.0.1", "localhost"]
    assert json.loads(values["APP_TRUSTED_PROXIES"]) == []
    target = tmp_path / "fresh"
    target.mkdir()
    setup_env.save_new(target, values)
    assert restore.validate_settings(target) == values
    assert (source / ".env").read_bytes() == original


@pytest.mark.parametrize("name,raw", [
    ("SMTP_SELF_ADDRESSES", '["secret$ALIAS"]'), ("SMTP_SELF_ADDRESSES", '[12]'),
    ("APP_ALLOWED_HOSTS", '["secret"] # extra'), ("APP_TRUSTED_PROXIES", '["secret"'),
    ("SMTP_PASSWORD", "'secret' 'extra'"), ("SMTP_PASSWORD", "'$" + "{secret}'"),
    ("IMAP_PASSWORD", "secret extra"), ("PYTHONPATH", "secret"),
])
def test_validate_settings_no_interpolation_or_error_leaks(tmp_path, name, raw):
    source = tmp_path / "backup"
    make_source(source)
    change_env(source, **{name: raw})
    with pytest.raises(updater.Stop) as exc:
        restore.validate_settings(source)
    assert str(exc.value) == restore.SETTINGS


@pytest.mark.parametrize("text", ["simple", "", "don't", "a\\b", "é $ # spaces"])
def test_canonical_quoting(text):
    assert restore._plain(setup_env.quoted(text)) == text


@pytest.mark.parametrize("text", ["path extra", "'a' 'b'", '"$' + '{VAR}"', "a\nb"])
def test_noncanonical(text):
    with pytest.raises((updater.Stop, ValueError)):
        restore._plain(text)


def test_refuse_existing_installation_before_docker(tmp_path, monkeypatch):
    make_source(tmp_path / "source")
    root = tmp_path / "existing"
    make_source(root)
    before = (root / ".env").read_bytes()
    journal = updater.private(root / ".community-updater") / "restore.json"
    monkeypatch.setattr(updater, "_helper_version", lambda: "0.15.0")
    with pytest.raises(FileExistsError):
        restore._prepare(root, tmp_path / "source", 9001, journal)
    assert not journal.exists() and (root / ".env").read_bytes() == before


def test_same_backup_and_port_required_after_interruption(tmp_path, monkeypatch):
    make_source(tmp_path / "source")
    root = tmp_path / "fresh"
    root.mkdir()
    journal = updater.private(root / ".community-updater") / "restore.json"
    monkeypatch.setattr(updater, "_helper_version", lambda: "0.15.0")
    updater.save(journal, dict(port=9001, manifest="other"))
    with pytest.raises(updater.Stop, match="ту же копию"):
        restore._prepare(root, tmp_path / "source", 9001, journal)
    digest = hashlib.sha256((tmp_path / "source/manifest.json").read_bytes()).hexdigest()
    updater.save(journal, dict(port=9001, manifest=digest))
    with pytest.raises(updater.Stop, match="ту же копию"):
        restore._prepare(root, tmp_path / "source", 9002, journal)
    assert not (root / ".env").exists()


def test_refuse_substituted_volume_before_first_start():
    labels = {"com.docker.compose.project": "mail-fixture", "com.docker.compose.volume": "postgres_data"}
    item = [{"Name": "mail-fixture_postgres_data", "Labels": labels, "Driver": "local",
             "Options": {"type": "none", "device": "/outside"}}]
    docker = SimpleNamespace(project="mail-fixture", run=lambda *a: json.dumps(item))
    with pytest.raises(updater.Stop):
        restore._volumes(docker)


def test_commit_already_happened_no_second_restore(tmp_path, monkeypatch):
    statements = []

    def sql(docker, db, query):
        statements.append(query)
        return b"a" * 32

    monkeypatch.setattr(restore, "_sql", sql)
    monkeypatch.setattr(updater.schema, "revision", lambda *a: updater.update_plan.SYNC)
    restore._restore_data(None, None, tmp_path, "fresh")
    assert statements == [restore._INSTANCE, restore._SANITIZE]


def free_port():
    with socket.socket() as test:
        test.bind(("127.0.0.1", 0))
        return test.getsockname()[1]


def copy_build_context(source, target):
    target.mkdir()
    for name in (*updater.LOCKED, ".dockerignore", "Dockerfile", "requirements.txt", "constraints.txt",
                 "LICENSE", "THIRD_PARTY_NOTICES.md", "deploy/hermes-mail/AGENTS.md", "scripts/index_attachment_indicators.py"):
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target / name)
    for name in ("alembic", "src", "static", "design"):
        shutil.copytree(source / name, target / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


@pytest.mark.skipif(os.environ.get("TEST_COMMUNITY_RESTORE_DOCKER") != "1", reason="requires disposable local Docker")
def test_restore_in_distinct_volumes_and_resume_after_interruption(tmp_path, monkeypatch):
    source = tmp_path / "original"
    target = tmp_path / "receiving folder"
    package = tmp_path / "validated"
    package.mkdir()
    copy_build_context(control.ROOT, target)
    values = make_source(source, APP_PORT=str(free_port()), APP_ALLOWED_HOSTS=json.dumps(["127.0.0.1", "localhost"]))
    shutil.copyfile(target / "docker-compose.yml", source / "docker-compose.yml")
    (source / "manifest.json").unlink()
    control.local_engine(source, values)
    old = updater.Docker(source)
    worker = control.Control(target)
    monkeypatch.setattr(control, "ROOT", target)
    raw = b"Subject: Demonstration\r\n\r\nSingle test message."
    digest = hashlib.sha256(raw).hexdigest()
    path = "/app/mail-storage/" + digest[:2] + "/" + digest + ".eml"
    marker = "/app/mail-storage/.updates/test-intent"
    starter = """
from pathlib import Path
import sys
f = Path(sys.argv[1])
f.parent.mkdir()
f.write_bytes(sys.stdin.buffer.read())
pending = Path(sys.argv[2])
pending.parent.mkdir(exist_ok=True)
pending.write_text("Test old request")
"""
    sql = f"""
    INSERT INTO emails(id,message_id,sender,recipients,received_at,subject,body_text,is_classified,is_archived,is_read,raw_archive_path)
      VALUES (1,'<mail@example.test>', 'sender@example.test','[]',now(),'Demo','Body',false,false,false, '{path}');
    INSERT INTO panel_sessions VALUES ('fixture', 4102444800);
    INSERT INTO panel_challenges VALUES ('fixture', 'target',4102444800);
    INSERT INTO compose_drafts(id,owner,lookup_key,mode,version,status,source,"to",cc,bcc,subject,body,
                               attachments,attachment_ids,updated_at,scheduled_at)
      SELECT status, 'fixture', 'probe', 'new', 1, status, '{{}}', '[]','[]','[]','Test','Retain this text',
             '[]', '[]',now(),now()+interval '1 day'
      FROM unnest(ARRAY['scheduled','grace','sending','copying','preparing']) AS statuses(status);
    """
    try:
        old.build(target, old.image)
        old.run(*old.compose, "up", "-d", "--wait", "--no-build", timeout=240)
        app, version, image = old.live()
        assert version == "0.15.0"
        old.run("exec", "-i", app, "python", "-c", starter, path, marker, data=raw)
        db = old.container("db")
        restore._sql(old, db, sql)
        old.backup(db, image, package)
        updater.save(package / "manifest.json", {"id": secrets.token_hex(16), "version": version})
        port = free_port()
        with updater.exclusive(updater.private(worker.folder)):
            interrupted = []

            def fail_once(message):
                if "архив" in message:
                    interrupted.append(True)
                    raise OSError("test interrupted")

            with pytest.raises(updater.Stop):
                restore.restore(target, package, port, fail_once)
            assert interrupted and not (target / ".env").exists()
            assert worker.status()["state"] == "fresh"
            try:
                restore.restore(target, package, port, lambda message: None)
            except updater.Stop as exc:
                if exc.__context__:
                    import traceback
                    trace = traceback.extract_tb(exc.__context__.__traceback__)
                    raise AssertionError((type(exc.__context__).__name__, [(t.name, t.lineno) for t in trace])) from None
                raise
        ready = worker.status()
        assert ready["state"] == "stopped" and ready["actions"] == ["start_restored"]
        new = updater.Docker(target)
        assert new.project != old.project and not control.containers(new, port)
        assert worker.perform("start_restored")["state"] == "running"
        restored_db = new.container("db")
        assert restore._sql(new, restored_db, restore._INSTANCE) != restore._sql(old, db, restore._INSTANCE)
        new.run("exec", new.container("app"), "test", "!", "-e", marker)
        assert restore._sql(new, restored_db, "SELECT count(*) FROM panel_sessions;") == b"0"
        assert restore._sql(new, restored_db, "SELECT count(*) FROM panel_challenges;") == b"0"
        assert restore._sql(new, restored_db, "SELECT status FROM compose_drafts ORDER BY status;").splitlines() == [
            b"copy_unknown", b"draft", b"draft", b"draft", b"unknown"]
        assert new.run("exec", new.container("app"), "cat", path) == raw
        assert restore._sql(old, db, "SELECT count(*) FROM panel_sessions;") == b"1"
        assert restore._sql(old, db, "SELECT count(*) FROM compose_drafts WHERE status='scheduled';") == b"1"
    finally:
        projects = {old.project: old}
        for path in [*worker.folder.glob("restore-mail-*"), target]:
            if (path / ".env").is_file():
                current = updater.Docker(path)
                projects[current.project] = current
        for generated in projects.values():
            assert generated.root.is_relative_to(tmp_path.resolve())
            generated.run(*generated.compose, "down", "--volumes", "--rmi", "local", timeout=100)
