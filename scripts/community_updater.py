"""Opt-in local Docker Compose supervisor. Run with python -I -B scripts/community_updater.py.

Only a version and an action cross from the panel to the supervisor. The panel
never receives a Docker socket, host mount, credential, or executable command.
"""
import contextlib
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import verify_update as trusted  # noqa: E402
sys.path.insert(0, str(ROOT / "src/api"))
import update_catalog as catalog  # noqa: E402


class Stop(Exception):
    """Fixed, safe operator-facing messages. Do not return Docker or HTTP output."""


def now():
    return datetime.now(UTC).isoformat()


def require(condition, message="Проверьте локальный проект Docker Compose и подключение к Docker."):
    if not condition:
        raise Stop(message)


def private(folder):
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    require(stat.S_ISDIR(info.st_mode) and not getattr(info, "st_reparse_tag", 0)
            and (os.name == "nt" or (info.st_uid == os.getuid() and not info.st_mode & 0o077)),
            "Закройте посторонним доступ к каталогу обновлений.")
    return folder


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(json.dumps(data, ensure_ascii=False).encode())
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


@contextlib.contextmanager
def exclusive(folder):
    with (folder / "worker.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def verified_stage(archive, target, folder, root):
    files = trusted.verify_signed(archive, target)
    # This updater swaps the panel image only. Never implicitly migrate data,
    # execute a downloaded Compose file, or change the trusted verifier.
    def locked(name):
        return name in {"alembic.ini", "docker-compose.yml", "scripts/verify_update.py"} or name.startswith("alembic/")
    expected = {"alembic.ini", "docker-compose.yml", "scripts/verify_update.py"}
    expected.update(p.relative_to(root).as_posix() for p in (root / "alembic").rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    require(expected == {name for name in files if locked(name)}
            and all(files[name] == (root / name).read_bytes().replace(b"\r\n", b"\n") for name in expected),
            "Для этого выпуска нужна ручная установка. Проверьте инструкции и резервную копию.")
    folder.mkdir(mode=0o700)
    for name, data in files.items():
        dest = folder / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("xb") as out:
            out.write(data)


# Read only a bounded intent; keep all host state outside the shared archive.
BRIDGE = """
import os, stat, sys, tempfile
from pathlib import Path
root = Path('/app/mail-storage/.updates')
root.mkdir(mode=0o700, exist_ok=True)
assert not root.is_symlink()
fd, tmp = tempfile.mkstemp(dir=root)
with os.fdopen(fd, 'wb') as out:
    out.write(sys.stdin.buffer.read())
os.replace(tmp, root / 'status.json')
try:
    with os.fdopen(os.open(root / 'request.json', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as f:
        if stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            data = f.read(1025)
            if len(data) <= 1024:
                sys.stdout.buffer.write(data)
except FileNotFoundError:
    pass
"""
HEALTH = """
import urllib.request
from src import __version__
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open('http://127.0.0.1:8000/login', timeout=5) as r:
    assert r.status==200
print(__version__)
"""


class Docker:
    def __init__(self, root):
        self.root = root
        self.config = root / ".env"
        require(self.config.is_file() and not self.config.is_symlink()
                and (root / "docker-compose.yml").is_file())
        content = self.config.read_bytes()
        names = re.findall(r"^COMPOSE_PROJECT_NAME=([^\r\n]*)", content.decode("utf8"), re.M)
        require(len(names) == 1 and re.fullmatch("mail-[a-f0-9]{16}", names[0]),
                "Нужна стандартная установка из мастера Community с файлом .env.")
        require(not re.search(rb"^(?:DOCKER_|BUILDX_|COMPOSE_(?!PROJECT_NAME=)|APP_ENV_FILE=)", content, re.M))
        self.env_hash = hashlib.sha256(content).digest()
        self.project = names[0]
        self.image = self.project + "-app"
        self.volume = self.project + "_mail_archive"
        self.exe = shutil.which("docker")
        require(self.exe)
        require(not any(os.environ.get(k) for k in ("DOCKER_HOST", "DOCKER_CONTEXT", "BUILDKIT_HOST",
                                                    "BUILDX_BUILDER", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")))
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "APPDATA",
                                     "LOCALAPPDATA", "TMP", "TEMP", "LANG", "XDG_RUNTIME_DIR", "USER", "COMSPEC"}}
        endpoint = self.run("context", "inspect", "--format", "{{.Endpoints.docker.Host}}").strip()
        require(endpoint.startswith((b"unix:///", b"npipe:////./pipe/")))
        self.env["DOCKER_HOST"] = endpoint.decode()
        require(b"--wait-timeout" in self.run("compose", "up", "--help"),
                "Обновите Docker Compose до версии с поддержкой --wait-timeout.")
        self.compose = ("compose", "--env-file", ".env", "-f", "docker-compose.yml", "-p", self.project)
        self.installation = self.identity()

    def identity(self):
        engine = self.run("info", "--format", "{{.ID}}").strip()
        require(engine and self.config.is_file() and not self.config.is_symlink())
        compose = self.root / "docker-compose.yml"
        require(compose.is_file() and not compose.is_symlink())
        parts = (self.project.encode(), os.fsencode(self.root), self.env["DOCKER_HOST"].encode(),
                 engine, self.config.read_bytes(), compose.read_bytes())
        return hashlib.sha256(b"".join(hashlib.sha256(part).digest() for part in parts)).hexdigest()

    def run(self, *args, data=b"", timeout=45, output=None):
        result = subprocess.run([self.exe, *args], input=data, stdout=output or subprocess.PIPE,
                                stderr=subprocess.DEVNULL, env=self.env, cwd=self.root, timeout=timeout, check=True)
        return result.stdout

    def container(self, service):
        line = self.run(*self.compose, "ps", "-q", service).decode().strip()
        require(re.fullmatch("[a-f0-9]{12,64}", line))
        return line

    def inspect(self, cid, field):
        return json.loads(self.run("inspect", "--format", "{{json ." + field + "}}", cid))

    def live(self):
        cid = self.container("app")
        labels = self.inspect(cid, "Config.Labels")
        require(labels["com.docker.compose.project"] == self.project and labels["com.docker.compose.service"] == "app")
        require(Path(labels["com.docker.compose.project.working_dir"]).resolve() == self.root)
        require(self.inspect(cid, "Config.Image") in {self.image, self.image + ":latest"})
        mounts = self.inspect(cid, "Mounts")
        require(not self.inspect(cid, "HostConfig.Privileged") and len(mounts) == 1
                and mounts[0]["Type"] == "volume" and mounts[0]["Name"] == self.volume
                and mounts[0]["Destination"] == "/app/mail-storage")
        version = self.run("exec", cid, "python", "-c", HEALTH).decode().strip()
        trusted.release_order(version)
        image = self.inspect(cid, "Image")
        require(re.fullmatch("sha256:[0-9a-f]{64}", image))
        return cid, version, image

    def exchange(self, cid, payload):
        return self.run("exec", "-i", cid, "python", "-I", "-B", "-c", BRIDGE, data=json.dumps(payload).encode())

    def build(self, folder, ref):
        self.run("build", "--tag", ref, str(folder), timeout=1200, output=subprocess.DEVNULL)
        return self.inspect(ref, "Id")

    def preflight(self, cid):
        require(hashlib.sha256(self.config.read_bytes()).digest() == self.env_hash,
                "Настройки изменились. Перезапустите компонент обновления.")
        db = self.container("db")
        require(any(m["Type"] == "volume" and m["Name"] == self.project + "_postgres_data"
                    and m["Destination"] == "/var/lib/postgresql/data" for m in self.inspect(db, "Mounts")))
        pg = int(self.run("exec", db, "psql", "-U", "mailuser", "-d", "mailagent", "-Atc",
                          "SELECT pg_database_size(current_database())"))
        size = int(self.run("exec", cid, "du", "-sk", "/app/mail-storage", timeout=600).split()[0])
        require(shutil.disk_usage(self.root).free > (size * 1024 + pg) * 2 + 512 * 1024 * 1024,
                "Недостаточно места для резервной копии и обновления.")
        return db

    def backup(self, db, image, path):
        require(self.identity() == self.installation)
        self.run(*self.compose, "stop", "-t", "90", "app", timeout=120)
        require(hashlib.sha256(self.config.read_bytes()).digest() == self.env_hash)
        with (path / ".env").open("xb") as out:
            out.write(self.config.read_bytes())
        with (path / "database.dump").open("xb") as out:
            self.run("exec", db, "pg_dump", "-Fc", "-U", "mailuser", "mailagent", output=out, timeout=3600)
        with (path / "database.dump").open("rb") as dump:
            require(dump.read(5) == b"PGDMP")
        with (path / "archive.tar").open("xb") as out:
            self.run("run", "--rm", "--network=none", "--read-only", "--mount",
                     "type=volume,source=" + self.volume + ",target=/archive,readonly",
                     "--entrypoint", "tar", image, "-C", "/archive", "-cf", "-", ".", output=out, timeout=7200)
        require((path / "archive.tar").stat().st_size >= 1024)
        checks = {}
        for item in path.iterdir():
            with item.open("rb") as stream:
                checks[item.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        save(path / "checksums.json", checks)

    def switch(self, image):
        require(self.identity() == self.installation)
        require(re.fullmatch("sha256:[0-9a-f]{64}", image))
        self.run("image", "tag", image, self.image)
        self.run(*self.compose, "up", "-d", "--no-build", "--force-recreate", "--no-deps", "--wait",
                 "--wait-timeout", "100", "app", timeout=160)

    def check(self, version, image):
        cid, current, running = self.live()
        require((version, image) == (current, running), "Проверка версии приложения не пройдена.")
        return cid


def valid_request(raw, current, lease, accepted):
    if not raw or len(raw) > 1024:
        return None
    try:
        job = json.loads(raw)
        if not isinstance(job, dict) or set(job) != {"action", "current", "version", "channel", "lease", "id", "updated_at"}:
            return None
        if not all(isinstance(value, str) for value in job.values()):
            return None
        age = time.time() - datetime.fromisoformat(job["updated_at"]).timestamp()
        if (job["lease"] != lease or job["current"] != current or not 0 <= age < 120
                or job["channel"] not in ("stable", "rc") or job["action"] not in ("install", "rollback")
                or job["id"] == accepted or not re.fullmatch("[a-f0-9]{32}", job["id"])):
            return None
        trusted.release_order(job["version"])
        return job
    except (ValueError, RecursionError, OverflowError, OSError):
        return None


class Supervisor:
    def __init__(self, docker, folder):
        self.docker = docker
        self.folder = folder
        self.state = folder / "state.json"
        self.journal = folder / "transaction.json"
        self.data = json.loads(self.state.read_bytes()) if self.state.is_file() else {"history": []}
        self.lease = uuid.uuid4().hex
        self.cid = None

    def publish(self):
        previous = self.data.get("previous")
        payload = dict(current=self.current, lease=self.lease, heartbeat=now(),
                       accepted=self.data.get("accepted"), job=self.data.get("job"),
                       history=self.data["history"], rollback=previous["version"] if previous else None)
        return self.docker.exchange(self.cid, payload)

    def report(self, phase, message, *, terminal=False):
        self.data["job"].update(phase=phase, message=message, updated_at=now())
        if terminal:
            self.data["history"] = [self.data["job"].copy(), *self.data["history"]][:10]
            self.data.pop("active", None)
        save(self.state, self.data)
        if terminal:
            self.lease = uuid.uuid4().hex
        if self.cid:
            self.publish()

    def recover(self):
        old = json.loads(self.journal.read_bytes())
        require(old["identity"] == self.docker.identity() == self.docker.installation,
                "Изменился проект, конфигурация или Docker. Проверьте прежнюю установку перед восстановлением.")
        self.data = json.loads(self.state.read_bytes())
        if self.data.get("active") != old["id"]:
            # The terminal state was durably recorded before interruption.
            require(self.data.get("accepted") == old["id"] and self.data["job"]["phase"] in ("completed", "recovered"))
            self.journal.unlink()
            return
        self.cid = None
        # An interrupted backup may have filled the disk. Logging must not
        # prevent the previous service from being started.
        with contextlib.suppress(OSError):
            self.report("restore", "Восстанавливаем прежнюю версию…")
        self.docker.switch(old["image"])
        self.cid = self.docker.check(old["version"], old["image"])
        self.current = old["version"]
        self.data.update(previous=old["previous"], running_image=old["image"])
        self.report("recovered", "Обновление прервано. Восстановлена версия " + self.current + ".", terminal=True)
        self.journal.unlink()

    def connect(self):
        if self.journal.exists():
            self.recover()
        self.cid, self.current, image = self.docker.live()
        if self.data.get("running_image") != image:
            self.data.pop("previous", None)
        if self.data.get("active"):
            self.report("failed", "Подготовка была прервана. Повторите действие.", terminal=True)
        self.publish()

    def tick(self):
        raw = self.publish()
        job = valid_request(raw, self.current, self.lease, self.data.get("accepted"))
        if not job:
            return
        self.data["active"] = self.data["accepted"] = job["id"]
        self.data["job"] = dict(version=job["version"], action=job["action"])
        try:
            self.apply(job)
        except (Exception, KeyboardInterrupt) as exc:
            if self.journal.exists():
                self.recover()
            else:
                message = str(exc) if isinstance(exc, (Stop, catalog.CatalogError)) else {
                    "verify": "Проверка подписи или архива не пройдена. Установка отменена.",
                    "build": "Не удалось собрать новый образ. Проверьте Docker и место на диске.",
                    "backup": "Не удалось подготовить резервную копию.",
                }.get(self.data["job"].get("phase"), "Не удалось завершить действие. Проверьте компонент обновления.")
                self.report("failed", message, terminal=True)
            if isinstance(exc, KeyboardInterrupt):
                raise

    def apply(self, job):
        target = job["version"]
        self.report("verify", "Проверяем установленную версию…")
        cid, current, old_image = self.docker.live()
        require((cid, current) == (self.cid, self.current))
        previous = self.data.get("previous")
        if job["action"] == "install":
            require(trusted.release_order(target) > trusted.release_order(current))
            self.report("download", "Получаем подписанный выпуск Community…")
            release = catalog.discover(current, job["channel"])
            require(release and release["version"] == target,
                    "Список выпусков изменился. Проверьте версию ещё раз.")
            with tempfile.TemporaryDirectory(dir=self.folder) as temp:
                archive = catalog.download(target, Path(temp) / "download")
                self.report("verify", "Проверяем подпись, содержимое и совместимость…")
                stage = Path(temp) / "stage"
                verified_stage(archive, target, stage, self.docker.root)
                self.report("build", "Собираем новый образ. Почта пока доступна…")
                image = self.docker.build(stage, self.docker.project + "-candidate:" + job["id"])
        else:
            require(previous and previous["version"] == target and target != current
                    and self.data.get("running_image") == old_image, "Копия этой версии недоступна.")
            image = previous["image"]
            require(self.docker.inspect(image, "Id") == image)
        self.report("backup", "Проверяем свободное место перед резервным копированием…")
        db = self.docker.preflight(cid)
        require(self.docker.live() == (cid, current, old_image))
        backup = private(self.folder / "backups") / uuid.uuid4().hex
        backup.mkdir(mode=0o700)
        self.docker.run("image", "tag", old_image, self.docker.project + "-previous:" + backup.name)
        self.report("backup", "Сохраняем базу, архив и настройки. Панель временно отключится…")
        require(self.docker.identity() == self.docker.installation)
        save(self.journal, dict(id=job["id"], image=old_image, version=current, previous=previous,
                                identity=self.docker.installation))
        self.cid = None
        self.docker.backup(db, old_image, backup)
        self.report("switch", "Запускаем версию " + target + "…")
        self.docker.switch(image)
        self.report("health", "Проверяем запуск и версию панели…")
        self.cid = self.docker.check(target, image)
        self.current = target
        self.data.update(previous={"version": current, "image": old_image}, running_image=image)
        self.report("completed", "Запущена версия " + target + ".", terminal=True)
        self.journal.unlink()


def main():
    if not sys.flags.isolated or sys.version_info < (3, 11) or len(sys.argv) != 1:
        raise SystemExit("Используйте Python 3.11+ и команду python -I -B scripts/community_updater.py")
    if os.name == "posix":
        os.umask(0o077)
    try:
        folder = private(ROOT / ".community-updater")
        with exclusive(folder):
            agent = Supervisor(Docker(ROOT), folder)
            agent.connect()
            print("Компонент обновления запущен. Для выхода нажмите Ctrl+C.", flush=True)
            while True:
                time.sleep(8)
                agent.tick()
    except KeyboardInterrupt:
        return
    except (Exception, SystemExit) as exc:
        message = str(exc) if isinstance(exc, Stop) else (
            "Компонент остановлен. Проверьте локальный Docker, права и наличие другого процесса. "
            "Для восстановления повторите запуск из прежнего каталога.")
        raise SystemExit(message) from None


if __name__ == "__main__":
    main()
