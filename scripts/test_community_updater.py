"""Local supervisor tests with synthetic releases, an in-memory CLI and a temporary project."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import community_updater as updater


PROJECT = "mail-0123456789abcdef"
CURRENT, TARGET = "0.9.0", "0.9.1"
OLD, NEW = ("sha256:" + digit * 64 for digit in "12")
APP, DB = "a" * 64, "b" * 64
LEASE = "c" * 32
LOCKED = {
    "alembic.ini": b"config\n",
    "alembic/env.py": b"env\n",
    "alembic/versions/latest.py": b"schema\n",
    "docker-compose.yml": b"compose\n",
    "scripts/verify_update.py": b"verifier\n",
}


def request(**changes):
    observed = datetime.now(UTC) - timedelta(seconds=1)
    return dict(action="install", current=CURRENT, version=TARGET, lease=LEASE,
                channel="stable", id="d" * 32, updated_at=observed.isoformat()) | changes


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No network calls, real signing tools or Docker daemon in supervisor unit tests")

    monkeypatch.setattr(updater.catalog, "_fetch", forbidden)
    monkeypatch.setattr(updater.subprocess, "run", forbidden)
    monkeypatch.setattr(updater.shutil, "which", lambda name: "fake-docker")
    for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "BUILDKIT_HOST", "BUILDX_BUILDER",
                "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        monkeypatch.delenv(key, raising=False)


def test_only_fresh_exact_intent_for_current_worker_is_accepted():
    def receive(raw, accepted=None):
        return updater.valid_request(raw, CURRENT, LEASE, accepted)

    valid = request()
    encoded = json.dumps(valid).encode()
    assert receive(encoded) == valid
    assert receive(encoded, valid["id"]) is None
    for raw in (b"", b"bad", b"[]", b"{}", b" " * 1025 + encoded):
        assert receive(raw) is None
    for key in valid:
        assert receive(json.dumps({k: v for k, v in valid.items() if k != key}).encode()) is None
    for changes in (dict(lease="e" * 32), dict(current="0.8.0"), dict(action="other"),
                    dict(channel="other"), dict(id="bad"), dict(version="latest"),
                    dict(version=1), dict(extra="PRIVATE"), dict(updated_at="bad"),
                    dict(updated_at=(datetime.now(UTC) - timedelta(seconds=121)).isoformat()),
                    dict(updated_at=(datetime.now(UTC) + timedelta(seconds=60)).isoformat())):
        assert receive(json.dumps(valid | changes).encode()) is None


@pytest.fixture
def root(tmp_path):
    for name, raw in LOCKED.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(raw.replace(b"\n", b"\r\n"))
    (tmp_path / ".env").write_bytes(f"COMPOSE_PROJECT_NAME={PROJECT}\n".encode())
    return tmp_path


@pytest.mark.parametrize("env", [
    "", "COMPOSE_PROJECT_NAME=mail-local", f"COMPOSE_PROJECT_NAME={PROJECT}\n" * 2,
    f"COMPOSE_PROJECT_NAME={PROJECT}\nCOMPOSE_FILE=other.yml",
    f"COMPOSE_PROJECT_NAME={PROJECT}\nAPP_ENV_FILE=other.env",
    f"COMPOSE_PROJECT_NAME={PROJECT}\nDOCKER_CONTEXT=other",
    f"COMPOSE_PROJECT_NAME={PROJECT}\nPOSTGRES_USER=other",
    f"COMPOSE_PROJECT_NAME={PROJECT}\n export POSTGRES_DB = other",
    f"COMPOSE_PROJECT_NAME={PROJECT}\nPOSTGRES_DB=other\nPOSTGRES_DB=mailagent",
    f"COMPOSE_PROJECT_NAME={PROJECT}\n  APP_ENV_FILE = custom.env",
])
def test_nonstandard_project_rejected_before_cli(root, env):
    (root / ".env").write_text(env, encoding="utf-8")
    with pytest.raises(updater.Stop):
        updater.Docker(root)


def test_remote_context_and_environment_override_refused(root, monkeypatch):
    run = Mock(return_value=b"ssh://host.example.test")
    monkeypatch.setattr(updater.Docker, "run", run)
    with pytest.raises(updater.Stop):
        updater.Docker(root)
    run.assert_called_once()
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    with pytest.raises(updater.Stop):
        updater.Docker(root)
    run.assert_called_once()


@pytest.mark.parametrize("change", ["add", "remove", *LOCKED])
def test_compatibility_is_checked_before_writing_files(root, change, monkeypatch):
    files = LOCKED.copy()
    if change == "add":
        files["alembic/versions/extra.py"] = b"migration"
    elif change == "remove":
        del files["alembic/versions/latest.py"]
    else:
        files[change] = b"different"
    monkeypatch.setattr(updater.trusted, "verify_signed", Mock(return_value=files))
    stage = root / "stage"
    with pytest.raises(updater.Stop, match="ручная установка"):
        updater.verified_stage(root / "release.zip", TARGET, stage, root)
    assert not stage.exists()


class FixtureCLI:
    """Run the actual Docker adapter against fixed responses and record externally visible steps."""

    def __init__(self, root):
        self.root = root
        self.engine_id = b"engine-1"
        self.events = []
        self.intent = b""
        self.running = self.tagged = OLD
        self.status = {}
        self.published = []
        self.free = 2 ** 32
        self.bad_start = False
        self.bad_backup = False
        self.interrupt_restore = False

    def run(self, *args, data=b"", timeout=None, output=None):
        if args[:2] == ("context", "inspect"):
            return b"unix:///var/run/docker.sock"
        if args == ("info", "--format", "{{.ID}}"):
            return self.engine_id
        if args == ("compose", "up", "--help"):
            return b"--wait-timeout"
        if args[0] == "compose":
            assert args[1:7] == ("--env-file", ".env", "-f", "docker-compose.yml", "-p", PROJECT)
            if args[7] == "ps":
                return {"app": APP, "db": DB}[args[-1]].encode()
            if args[7] == "stop":
                assert args[-1] == "app"
                self.events.append("stop")
                return b""
            if args[7] == "up":
                assert args[-1] == "app" and "--no-build" in args and "--no-deps" in args
                self.events.append("start-new" if self.tagged == NEW else "start-old")
                if self.tagged == OLD and self.interrupt_restore:
                    raise KeyboardInterrupt
                self.running = self.tagged
                return b""
        if args[0] == "inspect":
            field = args[2].removeprefix("{{json .").removesuffix("}}")
            return json.dumps(self.inspect(args[3], field)).encode()
        if args[:3] == ("exec", "-i", APP):
            self.status = json.loads(data)
            self.published.append(self.status)
            return self.intent
        if args[:3] == ("exec", APP, "python"):
            if self.running == NEW and self.bad_start:
                return b"0.9.2"
            return {OLD: CURRENT, NEW: TARGET}[self.running].encode()
        if args[:3] == ("exec", DB, "psql"):
            return b"2048"
        if args[:3] == ("exec", APP, "du"):
            return b"1024 /app/mail-storage"
        if args[:3] == ("exec", DB, "pg_dump"):
            self.events.append("database")
            assert "-Fc" in args
            output.write(b"BAD" if self.bad_backup else b"PGDMP-data")
            return b""
        if args[:2] == ("run", "--rm"):
            assert "--network=none" in args and "--read-only" in args
            assert any(PROJECT + "_mail_archive" in arg and "readonly" in arg for arg in args)
            self.events.append("archive")
            output.write(b"x" * 1024)
            return b""
        if args[:2] == ("image", "tag"):
            if args[3] == PROJECT + "-app":
                self.tagged = args[2]
                self.events.append("tag-new" if self.tagged == NEW else "tag-old")
            else:
                assert args[3].startswith(PROJECT + "-previous:")
                self.events.append("retain")
            return b""
        if args[0] == "build":
            stage = Path(args[-1])
            assert stage != self.root and (stage / "src/main.py").read_bytes() == b"candidate"
            self.events.append("build")
            return b""
        pytest.fail("Unexpected CLI call " + repr(args))

    def inspect(self, ref, field):
        if field == "Config.Labels":
            return {"com.docker.compose.project": PROJECT, "com.docker.compose.service": "app",
                    "com.docker.compose.project.working_dir": str(self.root)}
        if field == "Mounts":
            if ref == DB:
                return [dict(Type="volume", Name=PROJECT + "_postgres_data", Destination="/var/lib/postgresql/data")]
            return [dict(Type="volume", Name=PROJECT + "_mail_archive", Destination="/app/mail-storage")]
        if field == "HostConfig.Privileged":
            return False
        if field == "Id":
            return NEW if ref.startswith(PROJECT + "-candidate:") else ref
        return {"Config.Image": PROJECT + "-app", "Image": self.running}[field]

    def command(self, **changes):
        details = dict(lease=self.agent.lease, current=self.agent.current)
        self.intent = json.dumps(request(**(details | changes))).encode()
        self.agent.tick()

    def restart(self):
        self.agent = updater.Supervisor(updater.Docker(self.root), updater.private(self.root / ".community-updater"))
        self.agent.connect()


@pytest.fixture
def cli(root, monkeypatch):
    fake = FixtureCLI(root)
    monkeypatch.setattr(updater.Docker, "run", fake.run)
    monkeypatch.setattr(updater.shutil, "disk_usage", lambda path: SimpleNamespace(free=fake.free))
    fake.discover = Mock(return_value={"version": TARGET})
    fake.download = Mock(return_value=root / f"ai-mail-agent-community-{TARGET}.zip")
    fake.verify_signed = updater.trusted.verify_signed
    fake.verify = Mock(return_value=LOCKED | {"src/main.py": b"candidate"})
    monkeypatch.setattr(updater.catalog, "discover", fake.discover)
    monkeypatch.setattr(updater.catalog, "download", fake.download)
    monkeypatch.setattr(updater.trusted, "verify_signed", fake.verify)
    fake.restart()
    return fake


@pytest.mark.parametrize("unsupported", ["host_mount", "privileged"])
def test_nonstandard_app_is_rejected_before_sending_status(cli, monkeypatch, unsupported):
    original = cli.inspect

    def inspect(ref, field):
        value = original(ref, field)
        if ref == APP and unsupported == "privileged" and field == "HostConfig.Privileged":
            return True
        if ref == APP and unsupported == "host_mount" and field == "Mounts":
            return value + [dict(Type="bind", Destination="/custom")]
        return value

    monkeypatch.setattr(cli, "inspect", inspect)
    cli.published.clear()
    with pytest.raises(updater.Stop):
        cli.restart()
    assert not cli.published and not cli.events


def test_failed_signature_is_terminal_before_staging_or_build(cli, monkeypatch):
    (cli.root / "SHA256SUMS").write_bytes(b"manifest")
    (cli.root / "SHA256SUMS.sig").write_bytes(b"bad")
    monkeypatch.setattr(updater.trusted, "__file__", str(cli.root / "scripts/verify_update.py"))
    signature = Mock(side_effect=ValueError("PRIVATE"))
    unpack = Mock()
    monkeypatch.setattr(updater.trusted, "signed_digest", signature)
    monkeypatch.setattr(updater.trusted, "verify", unpack)
    cli.verify.side_effect = cli.verify_signed
    cli.command()
    cli.verify.assert_called_once_with(cli.download.return_value, TARGET)
    signature.assert_called_once_with(b"manifest", b"bad", TARGET)
    unpack.assert_not_called()
    assert cli.status["job"]["phase"] == "failed"
    assert "PRIVATE" not in json.dumps(cli.status)
    assert not cli.events and not cli.agent.journal.exists()
    assert not (cli.agent.folder / "backups").exists()


def test_changed_release_and_unavailable_rollback_cannot_switch_images(cli):
    cli.discover.return_value = {"version": "0.9.2"}
    cli.command()
    assert cli.status["job"]["phase"] == "failed"
    cli.command(action="rollback", id="e" * 32, version="0.8.0")
    assert cli.status["job"]["phase"] == "failed"
    cli.download.assert_not_called()
    assert not cli.events


def test_insufficient_space_and_changed_env_abort_before_stop(cli):
    cli.free = 1024
    cli.command()
    assert cli.status["job"]["phase"] == "failed"
    assert "места" in cli.status["job"]["message"]
    cli.free = 2 ** 32
    with (cli.root / ".env").open("ab") as out:
        out.write(b"\n# changed")
    cli.command(id="e" * 32)
    assert cli.status["job"]["phase"] == "failed"
    assert cli.events == ["build", "build"]
    assert not cli.agent.journal.exists()


def test_install_then_confirmed_rollback_keep_data_and_reject_replays(cli):
    cli.command()
    assert cli.events == ["build", "retain", "stop", "database", "archive", "tag-new", "start-new"]
    assert cli.status["job"]["phase"] == "completed" and cli.status["current"] == TARGET
    assert cli.status["rollback"] == CURRENT and not cli.agent.journal.exists()
    backup, = (cli.agent.folder / "backups").iterdir()
    assert (backup / ".env").read_bytes() == (cli.root / ".env").read_bytes()
    sums = json.loads((backup / "checksums.json").read_bytes())
    assert sums == {name: hashlib.sha256((backup / name).read_bytes()).hexdigest()
                    for name in (".env", "database.dump", "archive.tar")}
    cli.events.clear()
    cli.agent.tick()
    cli.restart()
    cli.agent.tick()
    assert not cli.events
    cli.command(action="rollback", version=CURRENT, id="f" * 32)
    assert cli.events == ["retain", "stop", "database", "archive", "tag-old", "start-old"]
    assert cli.running == OLD and cli.status["current"] == CURRENT
    assert [entry["action"] for entry in cli.status["history"]] == ["rollback", "install"]
    assert len(list(backup.parent.iterdir())) == 2 and backup.exists()
    assert cli.download.call_count == cli.verify.call_count == 1


@pytest.mark.parametrize("failure", ["bad_backup", "bad_start"])
def test_failed_backup_or_version_check_restores_old_image(cli, failure):
    setattr(cli, failure, True)
    cli.command()
    assert cli.status["job"]["phase"] == "recovered" and cli.running == OLD
    assert cli.events[-2:] == ["tag-old", "start-old"]
    assert ("tag-new" in cli.events) == (failure == "bad_start")
    assert not cli.agent.journal.exists() and "active" not in cli.agent.data
    before = cli.events.copy()
    cli.agent.tick()
    assert cli.events == before


def test_interrupted_recovery_is_resumed_once_from_durable_journal(cli):
    cli.bad_start = cli.interrupt_restore = True
    with pytest.raises(KeyboardInterrupt):
        cli.command()
    assert cli.agent.journal.exists() and cli.running == NEW
    assert json.loads(cli.agent.state.read_bytes())["job"]["phase"] == "restore"
    cli.events.clear()
    cli.interrupt_restore = False
    cli.restart()
    assert cli.events == ["tag-old", "start-old"]
    assert cli.status["job"]["phase"] == "recovered" and cli.running == OLD
    assert not cli.agent.journal.exists()
    cli.events.clear()
    cli.restart()
    cli.agent.tick()
    assert not cli.events and len(cli.status["history"]) == 1


def test_failed_terminal_write_does_not_discard_durable_transaction(cli, monkeypatch):
    save = updater.save
    failures = []

    def reject_commit(path, data):
        if path == cli.agent.state and data["job"]["phase"] == "completed":
            failures.append(True)
            raise OSError("Temporary storage failure")
        save(path, data)

    monkeypatch.setattr(updater, "save", reject_commit)
    cli.command()
    assert failures
    assert cli.events[-4:] == ["tag-new", "start-new", "tag-old", "start-old"]
    assert cli.running == OLD and not cli.agent.journal.exists()
    durable = json.loads(cli.agent.state.read_bytes())
    assert "active" not in durable and [job["phase"] for job in durable["history"]] == ["recovered"]
    cli.events.clear()
    cli.restart()
    assert not cli.events and cli.status["current"] == CURRENT


def test_terminal_feedback_already_uses_the_next_lease(cli):
    before = cli.agent.lease
    cli.command()
    terminal = [item["lease"] for item in cli.published if (item["job"] or {}).get("phase") == "completed"]
    assert before != cli.agent.lease
    assert set(terminal) == {cli.agent.lease}


def test_interrupted_notification_after_durable_commit_keeps_new_image(cli, monkeypatch):
    original = cli.agent.docker.exchange

    def interrupt_feedback(cid, status):
        if (status["job"] or {}).get("phase") == "completed":
            raise KeyboardInterrupt
        return original(cid, status)

    monkeypatch.setattr(cli.agent.docker, "exchange", interrupt_feedback)
    with pytest.raises(KeyboardInterrupt):
        cli.command()
    assert cli.running == NEW
    cli.events.clear()
    cli.restart()
    assert not cli.agent.journal.exists() and not cli.events
    assert cli.status["current"] == TARGET and cli.status["rollback"] == CURRENT
    assert cli.status["job"]["phase"] == "completed" and len(cli.status["history"]) == 1


def test_full_disk_cannot_block_restarting_old_app_after_backup_failure(cli, monkeypatch):
    save = updater.save
    failures = []

    def reject_restore_status(path, data):
        if path == cli.agent.state and data["job"]["phase"] == "restore":
            failures.append(True)
            raise OSError(28, "Disk full")
        save(path, data)

    def full_backup(db, image, path):
        cli.events.append("stop")
        raise OSError(28, "Disk full")

    monkeypatch.setattr(updater, "save", reject_restore_status)
    monkeypatch.setattr(cli.agent.docker, "backup", full_backup)
    cli.command()
    assert failures and cli.events[-3:] == ["stop", "tag-old", "start-old"]
    assert cli.running == OLD and cli.status["job"]["phase"] == "recovered"


@pytest.mark.parametrize("change", ["engine", ".env", "docker-compose.yml"])
def test_recovery_refuses_a_different_local_installation(cli, change):
    cli.bad_start = cli.interrupt_restore = True
    with pytest.raises(KeyboardInterrupt):
        cli.command()
    journal = cli.agent.journal.read_bytes()
    cli.events.clear()
    cli.interrupt_restore = False
    if change == "engine":
        cli.engine_id = b"engine-2"
    else:
        original = (cli.root / change).read_bytes()
        (cli.root / change).write_bytes(original + b"# changed\n")
    with pytest.raises(updater.Stop):
        cli.restart()
    assert not cli.events and cli.agent.journal.read_bytes() == journal
    if change == "engine":
        cli.engine_id = b"engine-1"
    else:
        (cli.root / change).write_bytes(original)
    cli.restart()
    assert cli.events == ["tag-old", "start-old"] and not cli.agent.journal.exists()


def test_reviewed_layout_pinned_and_unknown_files_rejected(root, monkeypatch):
    host = updater.ROOT
    migration = "alembic/versions/f4e3b2ca1100_flag_times.py"
    tracked = {p.relative_to(host).as_posix() for p in (host / "alembic").rglob("*")
               if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"}
    files = {path: (host / path).read_bytes().replace(b"\r\n", b"\n")
             for path in tracked | updater.LOCKED}
    complete = files
    sync = {"alembic/versions/f6b81d430014_sync.py", "alembic/sync_up.sql", "alembic/sync_down.sql"}
    assert updater.layout_digest(complete) == updater.LAYOUT[updater.schema.SYNC]
    files = {k: v for k, v in complete.items() if k not in sync}
    old = {k: v for k, v in files.items() if k != migration}
    assert updater.layout_digest(old) == updater.LAYOUT[updater.schema.OLD]
    assert updater.layout_digest(files) == updater.LAYOUT[updater.schema.NEW]
    base = root / "install"
    for name, value in old.items():
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.replace(b"\n", b"\r\n"))
    plan = updater.update_plan.migration("0.10.0", "0.11.0")
    verify = Mock(return_value=files)
    monkeypatch.setattr(updater.trusted, "verify_signed", verify)
    stage = root / "stage"
    for path in [migration, "alembic/env.py", "alembic/versions/new.py",
                 "docker-compose.yml", "scripts/verify_update.py", "alembic.ini"]:
        verify.return_value = files | {path: b"unreviewed"}
        with pytest.raises(updater.Stop):
            updater.verified_stage(None, "0.11.0", stage, base, current="0.10.0", plan=plan)
        assert not stage.exists()
    verify.return_value = files
    with pytest.raises(updater.Stop):
        updater.verified_stage(None, "0.11.0", stage, base, current="0.10.0")
    updater.verified_stage(None, "0.11.0", stage, base, current="0.10.0", plan=plan)
    assert (stage / migration).read_bytes() == files[migration]
    # The host may still contain the original verified 0.10 layout after a successful update.
    updater.verified_stage(None, "0.11.1", root / "patch", base, current="0.11.0")
    verify.return_value = old
    with pytest.raises(updater.Stop):
        updater.verified_stage(None, "0.11.1", root / "regression", base, current="0.11.0")
    plan = updater.update_plan.migration("0.13.0", "0.14.0")
    for path in sync:
        verify.return_value = complete | {path: b"unreviewed"}
        with pytest.raises(updater.Stop):
            updater.verified_stage(None, "0.14.0", root / "blocked", base, current="0.13.0", plan=plan)
    verify.return_value = complete
    with pytest.raises(updater.Stop):
        updater.verified_stage(None, "0.14.0", root / "blocked", base, current="0.10.0")
    assert not (root / "blocked").exists()
    updater.verified_stage(None, "0.14.0", root / "sync", base, current="0.13.0", plan=plan)
    assert updater.installed_layout(root / "sync") == updater.LAYOUT[updater.schema.SYNC]


@pytest.fixture
def migrating(cli, monkeypatch):
    global_current, global_target = "0.10.0", "0.11.0-rc.1"
    monkeypatch.setitem(globals(), "CURRENT", global_current)
    monkeypatch.setitem(globals(), "TARGET", global_target)
    cli.discover.return_value = {"version": TARGET}
    cli.restart()
    cli.agent.allow_legacy_migration = True
    monkeypatch.setattr(updater.trusted, "version", lambda source: TARGET)
    cli.rev, cli.database = updater.schema.OLD, "cluster-1"
    cli.trial = Mock()
    cli.cleanup = Mock()
    cli.moves = []
    monkeypatch.setattr(updater.Docker, "database_identity", lambda self, db: cli.database)
    monkeypatch.setattr(updater, "installed_layout", lambda root: updater.LAYOUT[updater.schema.OLD])
    monkeypatch.setattr(updater, "layout_digest", lambda files: updater.LAYOUT[updater.schema.NEW])
    monkeypatch.setattr(updater.schema, "revision", lambda docker, db: cli.rev)
    monkeypatch.setattr(updater.schema, "preflight", Mock())
    monkeypatch.setattr(updater.schema, "rehearse", cli.trial)
    monkeypatch.setattr(updater.schema, "cleanup", cli.cleanup)

    def transition(docker, db, before, after, txid, *, recover=False):
        assert cli.trial.called and db == DB
        record = json.loads(cli.agent.journal.read_bytes())
        assert record["transition_started"] and record["txid"] == txid
        assert "stop" in cli.events
        if not recover:
            assert before == cli.rev
        cli.rev = before if recover else after
        cli.moves.append((before, after, recover))

    monkeypatch.setattr(updater.schema, "transition", transition)
    return cli


@pytest.fixture
def syncing(migrating, monkeypatch):
    cli = migrating
    monkeypatch.setitem(globals(), "CURRENT", "0.13.0")
    monkeypatch.setitem(globals(), "TARGET", "0.14.0")
    cli.discover.return_value = {"version": TARGET}
    cli.rev = updater.schema.NEW
    monkeypatch.setattr(updater, "installed_layout", lambda root: updater.LAYOUT[updater.schema.NEW])
    monkeypatch.setattr(updater, "layout_digest", lambda files: updater.LAYOUT[updater.schema.SYNC])
    cli.restart()
    return cli


def test_old_panel_cannot_approve_sync_migration_and_rollback_needs_consent(syncing):
    cli = syncing
    cli.command(migration=True)
    assert cli.status["job"]["phase"] == "failed" and cli.events == []
    cli.agent.allow_legacy_migration = True
    cli.command(id="e"*32)
    assert cli.status["job"]["phase"] == "failed" and cli.events == []
    cli.agent.allow_sync_migration = True
    cli.command(id="a"*32)
    assert cli.rev == updater.schema.SYNC and cli.running == NEW
    assert cli.status["sync_migration_supported"] and not cli.agent.allow_sync_migration
    saved = json.loads(cli.agent.state.read_bytes())
    assert not saved.get("migration_previous") and not saved.get("previous")
    assert saved["sync_previous"]["version"] == CURRENT
    cli.restart()
    cli.command(id="f"*32, action="rollback", version=CURRENT)
    assert cli.status["job"]["phase"] == "failed" and cli.rev == updater.schema.SYNC
    cli.command(id="5"*32, action="rollback", version=CURRENT, migration=True)
    assert cli.rev == updater.schema.NEW and cli.running == OLD
    assert cli.status["job"]["phase"] == "completed" and cli.status["rollback"] is None
    assert len(cli.moves) == cli.trial.call_count == cli.cleanup.call_count == 2


def test_helper_version_accepts_windows_line_endings(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/__init__.py").write_bytes(b'__version__ = "0.14.0"\r\n')
    monkeypatch.setattr(updater, "ROOT", tmp_path)
    assert updater._helper_version() == "0.14.0"


def test_sync_migration_only_matches_exact_kit(syncing, monkeypatch):
    monkeypatch.setattr(updater.trusted, "version", lambda source: "0.14.1")
    syncing.agent.allow_sync_migration = True
    syncing.command()
    assert syncing.status["job"]["phase"] == "failed" and syncing.events == []


def test_skipping_flags_is_blocked_before_any_mutation(migrating, monkeypatch):
    monkeypatch.setitem(globals(), "TARGET", "0.14.0")
    migrating.agent.allow_sync_migration = True
    migrating.command()
    assert migrating.status["job"]["phase"] == "failed" and migrating.events == []
    assert not migrating.moves and not migrating.trial.called


def test_failed_sync_image_rolls_back_index(syncing):
    syncing.bad_start = True
    syncing.agent.allow_sync_migration = True
    syncing.command()
    assert syncing.status["job"]["phase"] == "recovered"
    assert syncing.rev == updater.schema.NEW and syncing.running == OLD
    assert [r for _, _, r in syncing.moves] == [False, True]


def test_migration_requires_consent_and_can_return_to_last_image(migrating):
    cli = migrating
    cli.agent.allow_legacy_migration = False
    cli.command()
    assert cli.status["job"]["phase"] == "failed" and cli.events == []
    cli.command(id="b"*32, migration=True)
    assert cli.status["job"]["phase"] == "failed" and cli.events == []
    cli.agent.allow_legacy_migration = True
    cli.command(id="a"*32)
    assert cli.rev == updater.schema.NEW and cli.running == NEW
    assert cli.status["job"]["phase"] == "completed" and cli.status["job"]["rehearsed"]
    assert cli.status["migration_supported"] is True
    assert cli.status["rollback"] == CURRENT
    assert cli.trial.call_args.args[-1] != "a"*32
    state = json.loads(cli.agent.state.read_bytes())
    assert state["previous"] is None and state["migration_previous"]["version"] == CURRENT
    cli.restart()
    cli.command(id="f"*32, action="rollback", version=CURRENT)
    assert cli.rev == updater.schema.NEW and cli.running == NEW
    assert cli.status["job"]["phase"] == "failed"
    cli.command(id="5"*32, action="rollback", version=CURRENT, migration=True)
    assert cli.rev == updater.schema.OLD and cli.running == OLD
    assert cli.status["job"]["phase"] == "completed" and cli.status["rollback"] is None
    assert len(cli.moves) == cli.trial.call_count == cli.cleanup.call_count == 2
    assert len(list((cli.agent.folder / "backups").iterdir())) == 2


def test_rollback_refuses_replaced_database_before_stop(migrating):
    cli = migrating
    cli.command(migration=True)
    cli.database = "cluster-2"
    cli.events.clear()
    cli.command(action="rollback", version=CURRENT, id="f"*32, migration=True)
    assert cli.status["job"]["phase"] == "failed" and not cli.events
    assert cli.running == NEW and cli.rev == updater.schema.NEW


def test_legacy_activation_bound_to_exact_helper_once(migrating):
    cli = migrating
    cli.command(version="0.11.1", migration=True)
    assert cli.status["job"]["phase"] == "failed" and cli.events == []
    cli.trial.side_effect = updater.schema.SchemaError("Пробная миграция не удалась.")
    cli.command(id="e"*32)
    assert cli.status["job"]["phase"] == "recovered"
    assert cli.rev == updater.schema.OLD and cli.running == OLD and not cli.moves
    assert cli.status["job"]["interrupted_at"] == "rehearsal"
    assert not cli.agent.allow_legacy_migration
    cli.command(id="f"*32)
    assert cli.status["job"]["phase"] == "failed" and cli.trial.call_count == 1


def test_invalid_or_tampered_backup_never_touches_schema(migrating, monkeypatch):
    cli = migrating
    backup = cli.agent.docker.backup

    def corrupt(db, image, path):
        backup(db, image, path)
        (path / "database.dump").write_bytes(b"PGDMP-wrong")

    monkeypatch.setattr(cli.agent.docker, "backup", corrupt)
    cli.command(migration=True)
    assert cli.status["job"]["phase"] == "recovered" and cli.rev == updater.schema.OLD
    cli.trial.assert_not_called()
    assert not cli.moves and "tag-new" not in cli.events


def test_failed_new_image_reverses_schema_before_restarting_previous(migrating):
    cli = migrating
    cli.bad_start = True
    cli.command(migration=True)
    assert cli.status["job"]["phase"] == "recovered"
    assert cli.running == OLD and cli.rev == updater.schema.OLD
    assert [r for _, _, r in cli.moves] == [False, True]
    assert not cli.agent.journal.exists() and cli.cleanup.call_count == 1


def test_failed_rollback_restores_new_schema_and_can_retry(migrating, monkeypatch):
    cli = migrating
    cli.command(migration=True)
    with monkeypatch.context() as patch:
        check = cli.agent.docker.check

        def fail_old(version, image):
            if image == OLD:
                raise updater.Stop()
            return check(version, image)

        patch.setattr(cli.agent.docker, "check", fail_old)
        cli.command(action="rollback", version=CURRENT, id="f"*32, migration=True)
    assert cli.status["job"]["phase"] == "recovered"
    assert cli.running == NEW and cli.rev == updater.schema.NEW
    assert cli.moves[-1] == (updater.schema.NEW, updater.schema.OLD, True)
    assert cli.status["rollback"] == CURRENT
    cli.command(action="rollback", version=CURRENT, id="9"*32, migration=True)
    assert cli.running == OLD and cli.rev == updater.schema.OLD


def test_restart_refuses_different_database_and_resumes_original(migrating, monkeypatch):
    cli = migrating
    with monkeypatch.context() as patch:
        # Simulate termination after the migration commit, before switching.
        patch.setattr(cli.agent.docker, "switch", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            cli.command(migration=True)
    assert cli.rev == updater.schema.NEW and cli.agent.journal.exists()
    assert json.loads(cli.agent.journal.read_bytes())["identity"] != cli.agent.docker.installation
    cli.database = "cluster-2"
    with pytest.raises(updater.Stop):
        cli.restart()
    assert cli.rev == updater.schema.NEW and len(cli.moves) == 1
    cli.database = "cluster-1"
    cli.restart()
    assert cli.rev == updater.schema.OLD and cli.running == OLD and len(cli.moves) == 2
    assert cli.status["job"]["phase"] == "recovered" and not cli.agent.journal.exists()


def test_crash_after_terminal_commit_only_retries_cleanup(migrating):
    cli = migrating
    cli.cleanup.side_effect = SystemExit
    with pytest.raises(SystemExit):
        cli.command(migration=True)
    assert cli.rev == updater.schema.NEW and cli.agent.journal.exists()
    cli.cleanup.side_effect = None
    cli.restart()
    assert cli.running == NEW and cli.rev == updater.schema.NEW and len(cli.moves) == 1
    assert cli.cleanup.call_count == 2 and not cli.agent.journal.exists()
