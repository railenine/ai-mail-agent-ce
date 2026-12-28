"""Local control of one standard Community Compose project. No shell or Docker socket in the panel."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import time

import community_updater as updater
import setup_env


ROOT = Path(__file__).resolve().parents[1]
BLOCKED = "Проверьте папку установки, файл .env и соответствие контейнеров этому проекту."
OFFLINE = "Запустите локальный Docker с Linux-контейнерами и Docker Compose. Затем повторите проверку."
PENDING = "Обновление не завершено. Запустите компонент обновлений для восстановления."
BUSY = "Сервером уже управляет другой процесс. Завершите его работу и повторите действие."
INCOMPLETE = "Запуск прервался. Повторите запуск в этой же папке."
UNKNOWN = "Состояние сервера изменилось. Обновите сведения и повторите действие."
ACTION_FAILED = "Действие не завершено. Проверьте Docker, свободное место и порт панели."
INSPECT = "\t".join("{{json ." + key + "}}" for key in (
    "Config.Labels", "Config.Image", "HostConfig.Privileged", "HostConfig.PortBindings",
    "Mounts", "State.Status",
)) + '\t{{if .State.Health}}{{json .State.Health.Status}}{{else}}""{{end}}'
# The initial setup code is useful only before an owner exists. Check the live
# panel (including its DB readiness), not just an old key left in the host file.
PROBE = """
import hashlib, http.client, os
from src import __version__
c = http.client.HTTPConnection('127.0.0.1', 8000, timeout=4)
c.request('GET', '/login')
r = c.getresponse()
if r.status == 303 and r.getheader('Location') == '/setup':
    print(__version__, hashlib.sha256(os.environ['APP_SETUP_KEY'].encode()).hexdigest())
elif r.status == 200:
    print(__version__, 'ready')
else:
    raise SystemExit(1)
"""


class Refused(Exception):
    """Only fixed messages may be displayed by the manager."""


def check(ok, message=BLOCKED):
    if not ok:
        raise Refused(message)


def regular(path):
    info = path.lstat()
    check(stat.S_ISREG(info.st_mode) and not getattr(info, "st_reparse_tag", 0))


def available(port):
    check(type(port) is int and 1024 <= port <= 65535, "Выберите порт от 1024 до 65535.")
    with socket.socket() as test:
        try:
            test.bind(("127.0.0.1", port))
        except OSError:
            raise Refused("Порт занят или недоступен. Освободите его или выберите другой.") from None


def executable(root):
    # Older Python versions on Windows may prefer a program in the current
    # directory. Never resolve a Docker CLI relative to an unpacked project.
    exe = shutil.which("docker")
    check(exe and Path(exe).is_absolute(), OFFLINE)
    binary = Path(exe).resolve()
    check(not binary.is_relative_to(ROOT) and not binary.is_relative_to(root))
    return exe


def local_engine(root, values=None):
    """Check Docker before creating any private file in a new installation."""
    exe = executable(root)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("COMPOSE_", "DOCKER_", "BUILDX_"))}

    def run(*args):
        return subprocess.run([exe, *args], cwd=root, env=env, timeout=15, check=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()

    endpoint = run("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    check(endpoint.startswith((b"unix:///", b"npipe:////./pipe/")), "Выберите локальный контекст Docker.")
    env["DOCKER_HOST"] = endpoint.decode()
    check(run("info", "--format", "{{.OSType}}") == b"linux" and
          b"--wait-timeout" in run("compose", "up", "--help"), OFFLINE)
    if values is None:
        return
    project = values["COMPOSE_PROJECT_NAME"]
    check(not run("ps", "--all", "--quiet", "--no-trunc", "--filter",
                  "label=com.docker.compose.project=" + project))
    check(not run("volume", "ls", "--quiet", "--filter", "name=" + project + "_"))
    engine = run("info", "--format", "{{.ID}}")
    check(engine, OFFLINE)
    # Mirror Docker.identity() before the first write. Even if Docker goes
    # away right after publishing .env, a retry is bound to this exact engine,
    # directory, configuration and reviewed Compose file.
    parts = (project.encode(), os.fsencode(root), endpoint, engine,
             setup_env.build_env(values).encode(), (root / "docker-compose.yml").read_bytes())
    return hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in parts)).hexdigest()


def configuration(root):
    path = root / ".env"
    regular(path)
    check(path.stat().st_size <= 65536)
    lines = path.read_text("utf8").splitlines()
    check(lines and lines[0] == setup_env.HEADER)
    values = {}
    for line in lines[1:]:
        name, sep, value = line.partition("=")
        check(sep and re.fullmatch(r"[A-Z][A-Z_0-9]*", name) and name not in values)
        check(not name.startswith(("DOCKER_", "BUILDX_", "BUILDKIT_", "APP_ENV_FILE"))
              and (not name.startswith("COMPOSE_") or name == "COMPOSE_PROJECT_NAME"))
        values[name] = value
    check(re.fullmatch(r"mail-[0-9a-f]{16}", values.get("COMPOSE_PROJECT_NAME", "")))
    check(re.fullmatch(r"[1-9][0-9]{0,4}", values.get("APP_PORT", "")))
    check(1 <= int(values["APP_PORT"]) <= 65535)
    check(values.get("DATABASE_USE_POSTGRES") == "true" and values.get("POSTGRES_HOST") == "db"
          and values.get("POSTGRES_PORT") == "5432" and values.get("POSTGRES_DB") == "mailagent"
          and values.get("POSTGRES_USER") == "mailuser" and values.get("POSTGRES_PASSWORD")
          and values.get("APP_AUTH_ENABLED") == "true" and values.get("APP_AUTH_PASSWORD"))
    return values


def containers(docker, port):
    """Select by project label, validate ownership, then address immutable IDs only."""
    ids = docker.run("ps", "--all", "--quiet", "--no-trunc", "--filter",
                     "label=com.docker.compose.project=" + docker.project).decode().split()
    check(len(ids) <= 2 and all(re.fullmatch(r"[a-f0-9]{64}", cid) for cid in ids))
    result = {}
    if not ids:
        return result
    lines = docker.run("inspect", "--type", "container", "--format", INSPECT, *ids).decode().splitlines()
    for cid, line in zip(ids, lines, strict=True):
        labels, image, privileged, ports, mounts, status, health = map(json.loads, line.split("\t"))
        prefix = "com.docker.compose."
        service = labels[prefix + "service"]
        check(service in {"app", "db"} and service not in result and labels[prefix + "project"] == docker.project)
        check(Path(labels[prefix + "project.working_dir"]).resolve() == docker.root and
              Path(labels[prefix + "project.config_files"]).resolve() == docker.root / "docker-compose.yml")
        check(privileged is False and len(mounts) == 1 and mounts[0]["Type"] == "volume")
        if service == "app":
            check(image in {docker.image, docker.image + ":latest"})
            check(ports == {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]})
            check(mounts[0]["Name"] == docker.volume and mounts[0]["Destination"] == "/app/mail-storage")
        else:
            check(image == "postgres:16-alpine" and not ports)
            check(mounts[0]["Name"] == docker.project + "_postgres_data"
                  and mounts[0]["Destination"] == "/var/lib/postgresql/data")
        check(status in {"running", "created", "exited", "restarting"})
        result[service] = (cid, status, health)
    return result


def report(state, message, *actions, port=None, version=None, setup=False):
    return dict(state=state, port=port, version=version, setup=setup, message=message, actions=list(actions))


class Control:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.folder = self.root / ".community-updater"
        self.pending = self.folder / "transaction.json"
        self.creating = self.folder / "installing.json"
        self.restoring = self.folder / "restore.json"
        self.restored = self.folder / "restored.json"

    def _layout(self):
        check(not any(name.upper().startswith(("DOCKER_", "BUILDKIT_", "BUILDX_", "COMPOSE_"))
                      or name.upper() in {"APP_ENV_FILE", "APP_SETUP_KEY"} for name in os.environ),
              "Уберите переопределения Docker, Compose и настроек установки из окружения.")
        layout = updater.installed_layout(self.root)
        # An image upgrade deliberately keeps the original host directory.
        # Only allow the older pinned layouts for existing, selected installations.
        check(layout == updater.LAYOUT[updater.update_plan.SYNC] or
              (self.root != ROOT and (self.root / ".env").is_file() and layout == updater.LAYOUT[updater.update_plan.NEW]))
        if os.path.lexists(self.folder):
            updater.private(self.folder)
            for path in (self.pending, self.creating, self.restoring, self.restored,
                         self.folder / "worker.lock", self.folder / "state.json"):
                if os.path.lexists(path):
                    regular(path)

    def _existing(self):
        config = configuration(self.root)
        executable(self.root)
        docker = updater.Docker(self.root)
        check(config["COMPOSE_PROJECT_NAME"] == docker.project)
        found = containers(docker, int(config["APP_PORT"]))
        return config, docker, found

    def validated_docker(self):
        """Caller holds updater.exclusive. Allow the updater to repair an interrupted switch."""
        try:
            self._layout()
            _, docker, found = self._existing()
            check("db" in found and (self.pending.exists() or "app" in found))
            return docker
        except Exception:
            raise updater.Stop(BLOCKED) from None

    def _snapshot(self):
        self._layout()
        if self.restoring.exists():
            check(self.root == ROOT and not self.pending.exists())
            port = json.loads(self.restoring.read_bytes())["port"]
            check(type(port) is int and 1024 <= port <= 65535)
            return (report("fresh", "Восстановление прервано. Повторно укажите ту же копию и порт.",
                           port=port), None, {}, {})
        if self.pending.exists():
            docker = self.validated_docker()
            return report("blocked", PENDING, "updates_on"), docker, {}, {}
        if not os.path.lexists(self.root / ".env"):
            check(self.root == ROOT and (not self.folder.exists() or
                  all(p.name == "worker.lock" for p in self.folder.iterdir())))
            setup_env.require_fresh(self.root)
            local_engine(self.root)
            return (report("fresh", "Выберите порт для панели. Данные останутся на этом компьютере.", "install"),
                    None, {}, {})

        config, docker, found = self._existing()
        port = int(config["APP_PORT"])
        if self.restored.exists():
            from backup_restore import check_ready
            check(self.root == ROOT and self.creating.is_file() and not self.pending.exists())
            check_ready(docker, self.restored)
            return (dict(report("stopped", "Данные восстановлены. Остановите прежний сервер перед запуском.",
                                "start_restored", port=port), restored=True), docker, found, config)
        if len(found) != 2:
            # Only resume a build started here. A missing container in an older
            # installation may reflect a changed context or a newer image.
            check(self.root == ROOT and self.creating.is_file() and not (self.folder / "state.json").exists() and
                  json.loads(self.creating.read_bytes()) == docker.installation)
        active = [s for s, (_, status, _) in found.items() if status in {"running", "restarting"}]
        if len(active) == 2 and all(row[2] == "healthy" for row in found.values()):
            version, mode = docker.run("exec", found["app"][0], "python", "-c", PROBE).decode().split()
            updater.trusted.release_order(version)
            if mode != "ready":
                key = config.get("APP_SETUP_KEY", "")
                check(re.fullmatch(r"[a-f0-9]{64}", key) and hashlib.sha256(key.encode()).hexdigest() == mode)
                state = report("running", "Получите код и создайте владельца в мастере настройки.",
                               "stop", "restart", "code", port=port, version=version, setup=True)
            else:
                state = report("running", "Панель и база данных работают.", "stop", "restart",
                               port=port, version=version)
        elif not active and len(found) == 2:
            state = report("stopped", "Контейнеры остановлены. Письма и настройки сохранены.", "start", port=port)
        else:
            state = report("partial", INCOMPLETE, "start", *(["stop"] if active else []), port=port)
        return state, docker, found, config

    def status(self):
        try:
            return self._snapshot()[0]
        except Refused as exc:
            return report("offline" if str(exc) == OFFLINE else "blocked", str(exc))
        except (FileNotFoundError, subprocess.SubprocessError):
            return report("offline", OFFLINE)
        except Exception:
            return report("blocked", BLOCKED)

    def _install(self, port):
        available(port)
        values = setup_env.web_settings(dict(APP_PORT=str(port), **setup_env.docker_settings(),
                                             APP_ALLOWED_HOSTS=json.dumps(["127.0.0.1", "localhost"]),
                                             APP_TRUSTED_PROXIES="[]"))
        expected = local_engine(self.root, values)
        updater.save(self.creating, expected)
        try:
            setup_env.save_new(self.root, values)
        except Exception:
            if not os.path.lexists(self.root / ".env"):
                self.creating.unlink(missing_ok=True)
            raise
        _, docker, found = self._existing()
        check(not found and docker.installation == expected)
        return docker

    def _operate(self, action, port):
        state, docker, found, config = self._snapshot()
        check(action in state["actions"] and (action == "install" or port is None), UNKNOWN)
        if action == "code":
            return dict(state, code=setup_env.installation_code(config["APP_SETUP_KEY"]))
        if action == "install":
            docker = self._install(port)
        check(docker.identity() == docker.installation)
        if action in {"stop", "restart"}:
            for name in ("app", "db"):
                if name in found and found[name][1] in {"running", "restarting"}:
                    docker.run("stop", "--time", "90", found[name][0], timeout=120)
        if action != "stop":
            if len(found) != 2:
                build = "--no-build" if action == "start_restored" else "--build"
                docker.run(*docker.compose, "up", "-d", build, "--no-recreate", "--wait",
                           "--wait-timeout", "180", timeout=1440, output=subprocess.DEVNULL)
            else:
                # Restart the exact containers, preserving any image selected by the updater.
                for name in ("db", "app"):
                    cid = found[name][0]
                    if action == "restart" or found[name][1] not in {"running", "restarting"}:
                        docker.run("start", cid)
                    end = time.monotonic() + 120
                    while docker.inspect(cid, "State.Health.Status") != "healthy":
                        check(time.monotonic() < end, ACTION_FAILED)
                        time.sleep(2)
        if action == "start_restored":
            docker.live()
            self.restored.unlink()
        result = self._snapshot()[0]
        if action == "stop" and len(found) < 2:
            check("stop" not in result["actions"], ACTION_FAILED)
        else:
            check(result["state"] == ("stopped" if action == "stop" else "running"), ACTION_FAILED)
            self.creating.unlink(missing_ok=True)
        return result

    def perform(self, action, port=None):
        try:
            check(action in ("install", "start", "start_restored", "stop", "restart", "code"), UNKNOWN)
            self._layout()
            with updater.exclusive(updater.private(self.folder)):
                return self._operate(action, port)
        except Refused as exc:
            message = str(exc)
        except (BlockingIOError, PermissionError):
            message = BUSY
        except Exception:
            message = ACTION_FAILED
        return dict(self.status(), error=True, message=message)
