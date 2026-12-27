"""Use real wizard files and locks with a synthetic local Docker daemon."""
import hashlib
import json
import os
import re
import socket
import subprocess
from types import SimpleNamespace

import pytest

import server_control as host

APP, DB = "a" * 64, "b" * 64


@pytest.fixture
def box(tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp("ce")
    root = tmp_path.resolve() / "a b"
    root.mkdir()
    state = SimpleNamespace(control=host.Control(root), root=root, commands=[], settings={}, fail_build=False,
                            owner=False, engine=b"engine", services={}, alter=lambda cid, row: None)
    for key in list(os.environ):
        if key.upper().startswith(("DOCKER_", "BUILDKIT_", "BUILDX_", "COMPOSE_")):
            monkeypatch.delenv(key)
    for key in ("APP_ENV_FILE", "APP_SETUP_KEY"):
        monkeypatch.delenv(key, raising=False)
    # The controller checks hashes for all locked paths, with both line endings.
    for file in [*(host.ROOT / name for name in host.updater.LOCKED),
                 *(file for file in (host.ROOT / "alembic").rglob("*")
                   if file.is_file() and "__pycache__" not in file.parts and file.suffix != ".pyc")]:
        target = root / file.relative_to(host.ROOT)
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(file.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(host.shutil, "which", lambda _: str(tmp_path / "fake-docker"))

    def info(cid):
        project = state.settings["COMPOSE_PROJECT_NAME"]
        service = "app" if cid == APP else "db"
        labels = {"com.docker.compose." + name: value for name, value in {
            "service": service, "project": project, "project.working_dir": str(root),
            "project.config_files": str(root / "docker-compose.yml"),
        }.items()}
        if service == "app":
            image = project + "-app"
            target, volume = "/app/mail-storage", "_mail_archive"
            ports = {"8000/tcp": [dict(HostIp="127.0.0.1", HostPort=state.settings["APP_PORT"])]}
        else:
            image, ports = "postgres:16-alpine", {}
            target, volume = "/var/lib/postgresql/data", "_postgres_data"
        mounts = [dict(Type="volume", Name=project + volume, Destination=target)]
        row = [labels, image, False, ports, mounts, state.services[cid], "healthy"]
        state.alter(cid, row)
        return "\t".join(map(json.dumps, row))

    def run(command, **kwargs):
        assert command[0] == str(tmp_path / "fake-docker")
        assert kwargs["cwd"] == root and not kwargs.get("shell")
        assert kwargs["stderr"] == subprocess.DEVNULL and kwargs["check"]
        args = command[1:]
        state.commands.append(args)
        if args[:2] == ["context", "inspect"]:
            raw = b"unix:///var/run/docker.sock"
        elif args[0] == "info":
            raw = b"linux" if args[-1] == "{{.OSType}}" else state.engine
        elif args == ["compose", "up", "--help"]:
            raw = b"--wait-timeout 123"
        elif args[0] == "ps":
            if (root / ".env").exists():
                assert args[-1].endswith(host.configuration(root)["COMPOSE_PROJECT_NAME"])
                if getattr(state, "disconnect_after_save", False):
                    state.disconnect_after_save = False
                    raise subprocess.CalledProcessError(1, ["private-output"])
            raw = "\n".join(state.services).encode()
        elif args[:2] == ["volume", "ls"]:
            raw = getattr(state, "volumes", b"")
        elif args[0] == "inspect" and "--type" in args:
            assert args[1:5] == ["--type", "container", "--format", host.INSPECT]
            raw = "\n".join(info(cid) for cid in args[5:]).encode()
        elif args[0] == "compose" and "--build" in args:
            assert "--no-recreate" in args and "--wait" in args
            state.settings = host.configuration(root)
            if state.fail_build:
                raise subprocess.CalledProcessError(1, ["private-output"])
            state.services = {DB: "running", APP: "running"}
            raw = b""
        elif args[0] == "inspect" and args[-1] in (APP, DB):
            raw = b'"healthy"'
        elif args[0] in ("stop", "start"):
            state.services[args[-1]] = "running" if args[0] == "start" else "exited"
            raw = b""
        elif args[0] == "exec":
            assert args == ["exec", APP, "python", "-c", host.PROBE]
            mode = "ready" if state.owner else hashlib.sha256(state.settings["APP_SETUP_KEY"].encode()).hexdigest()
            raw = ("0.11.0 " + mode).encode()
        else:
            pytest.fail("Unexpected Docker operation")
        return SimpleNamespace(stdout=raw)

    monkeypatch.setattr(host.subprocess, "run", run)
    return state


def install(box):
    with socket.socket() as test:
        test.bind(("127.0.0.1", 0))
        port = test.getsockname()[1]
    return box.control.perform("install", port)


def test_install_code_and_exact_container_lifecycle(box):
    control = box.control
    assert control.status()["actions"] == ["install"]
    first = install(box)
    assert first["state"] == "running" and first["setup"] and "code" not in first
    assert first["port"] == int(box.settings["APP_PORT"])
    assert box.settings["IMAP_ENABLED"] == box.settings["MAIL_SYNC_ON_START"] == "false"
    code = control.perform("code")
    assert re.fullmatch(r"[0-9]{13}-[-_a-zA-Z0-9]{24}", code["code"])
    assert box.settings["APP_SETUP_KEY"] not in json.dumps(code)
    assert control.perform("install", first["port"])["error"]
    box.owner = True
    assert control.status()["setup"] is False
    assert control.perform("code")["error"] and "code" not in control.perform("code")
    original = (box.root / ".env").read_bytes()
    assert control.perform("stop")["state"] == "stopped"
    assert control.perform("start")["state"] == "running"
    assert control.perform("restart")["state"] == "running"
    assert (box.root / ".env").read_bytes() == original
    assert sum("--build" in cmd for cmd in box.commands) == 1
    assert [cmd[-1] for cmd in box.commands if cmd[0] in ("stop", "start")] == [APP, DB, DB, APP] * 2
    assert not any("down" in cmd or "--volumes" in cmd for cmd in box.commands)


@pytest.mark.parametrize("port", [None, False, "8000", 0, 1023, 65536, 1.0, ["80"]])
def test_reject_invalid_port_without_writes(box, port):
    assert box.control.perform("install", port)["error"]
    assert not (box.root / ".env").exists()


def test_port_in_use_and_docker_offline(box, monkeypatch):
    with socket.socket() as test:
        test.bind(("127.0.0.1", 0))
        test.listen(1)
        assert box.control.perform("install", test.getsockname()[1])["error"]
    monkeypatch.setattr(host.shutil, "which", lambda _: None)
    assert box.control.status()["state"] == "offline"
    assert install(box)["error"]
    assert not (box.root / ".env").exists()


def test_only_current_unmodified_install_can_resume(box):
    box.fail_build = True
    failed = install(box)
    assert failed["error"] and failed["state"] == "partial" and failed["actions"] == ["start"]
    assert "private-output" not in json.dumps(failed)
    original = (box.root / ".env").read_bytes()
    box.fail_build = False
    box.engine = b"another-engine"
    assert box.control.perform("start")["error"]
    box.engine = b"engine"
    assert box.control.perform("start")["state"] == "running"
    assert (box.root / ".env").read_bytes() == original
    assert not box.control.creating.exists()
    box.services.clear()
    assert box.control.status()["state"] == "blocked"
    assert box.control.perform("start")["error"]


def test_stale_install_marker_cannot_replace_updated_project(box):
    box.fail_build = True
    assert install(box)["error"]
    (box.control.folder / "state.json").write_text("{}")
    box.fail_build = False
    assert box.control.perform("start")["error"]
    assert sum("--build" in cmd for cmd in box.commands) == 1


def test_disconnect_after_env_creation_only_resumes_same_project(box):
    box.disconnect_after_save = True
    failed = install(box)
    assert failed["error"] and failed["actions"] == ["start"]
    assert not any("--build" in cmd for cmd in box.commands)
    config = box.root / ".env"
    original = config.read_bytes()
    box.engine = b"other"
    assert box.control.status()["actions"] == []
    box.engine = b"engine"
    config.write_bytes(original + b"DEBUG_EXTRA=false\n")
    assert box.control.status()["actions"] == []
    config.write_bytes(original)
    assert box.control.perform("start")["state"] == "running"
    assert config.read_bytes() == original and not box.control.creating.exists()


def test_failed_env_save_can_retry_cleanly(box, monkeypatch):
    def fail(*args):
        raise OSError

    with monkeypatch.context() as change:
        change.setattr(host.setup_env, "save_new", fail)
        assert install(box)["error"]
    assert not box.control.creating.exists() and not (box.root / ".env").exists()
    assert install(box)["state"] == "running"


def test_unknown_volumes_are_not_reused(box):
    box.volumes = b"existing"
    assert install(box)["error"] and not box.control.creating.exists()
    assert not (box.root / ".env").exists()
    assert not any("--build" in cmd for cmd in box.commands)


def test_docker_cli_must_not_come_from_checkout(box, monkeypatch):
    monkeypatch.setattr(host.shutil, "which", lambda _: str(box.root / "docker.exe"))
    assert install(box)["error"] and not box.commands


@pytest.mark.parametrize("bad", ["directory", "volume", "container", "port", "privileged", "image"])
def test_mismatched_or_exposed_project_is_never_changed(box, bad):
    assert install(box)["state"] == "running"

    def change(cid, row):
        if cid == APP:
            if bad == "directory":
                row[0]["com.docker.compose.project.working_dir"] = str(box.root.parent)
            elif bad == "volume":
                row[4][0]["Name"] = "different-volume"
            elif bad == "container":
                row[0]["com.docker.compose.service"] = "db"
            elif bad == "port":
                row[3]["8000/tcp"][0]["HostIp"] = "0.0.0.0"
            elif bad == "privileged":
                row[2] = True
            else:
                row[1] = "unknown"

    box.alter = change
    assert box.control.status()["state"] == "blocked"
    assert box.control.perform("stop")["error"]
    with pytest.raises(host.updater.Stop):
        box.control.validated_docker()
    assert all(value == "running" for value in box.services.values())


def test_updater_lock_and_pending_transaction(box):
    assert install(box)["state"] == "running"
    with host.updater.exclusive(box.control.folder):
        assert box.control.perform("restart")["error"]
    box.control.pending.write_text("{}")
    assert box.control.status()["actions"] == ["updates_on"]
    assert box.control.perform("stop")["error"]
    assert box.control.perform("updates_on")["error"]
    assert box.control.validated_docker().project == box.settings["COMPOSE_PROJECT_NAME"]
    assert not any(cmd[0] == "stop" for cmd in box.commands)


def test_unknown_layout_and_host_overrides(box, monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("DOCKER_CONTEXT", "other")
        assert install(box)["error"]
    (box.root / "docker-compose.yml").write_text("services: {}")
    assert box.control.status()["state"] == "blocked"
    assert install(box)["error"]
    assert not box.commands


def test_foreign_checkout_cannot_build_or_accept_unknown_env(box, monkeypatch):
    with monkeypatch.context() as change:
        change.setattr(host, "ROOT", box.root.parent / "other")
        assert install(box)["error"] and not box.commands
    assert install(box)["state"] == "running"
    monkeypatch.setattr(host, "ROOT", box.root.parent / "other")
    assert box.control.perform("restart")["state"] == "running"
    with (box.root / ".env").open("a") as out:
        out.write("COMPOSE_FILE=other.yml\n")
    assert box.control.perform("stop")["error"]
