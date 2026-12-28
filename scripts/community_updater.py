"""Opt-in local Docker Compose supervisor. Run with python -I -B scripts/community_updater.py.

Only a version, action and confirmation cross from the panel to the supervisor. The panel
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
import update_schema as schema  # noqa: E402
sys.path.insert(0, str(ROOT / "src/api"))
import update_catalog as catalog  # noqa: E402
import update_plan  # noqa: E402

# These are digests of the entire reviewed Compose, verifier and Alembic
# layouts. A signed but unknown migration is still a manual upgrade.
LAYOUT = {
    update_plan.OLD: "85acc4f12b9c9c3853ef373fc7e4ddd54e22d631119420674b7f667f2f7fc858",
    update_plan.NEW: "188e43b4a59c8d2eeb2a1e7c589776fb766092771a3fa7322207b71c8a47bf34",
    update_plan.SYNC: "2945fb2b1cb92e701a1da23482c0f1fc896466c31385f0c75f47df70e90ab421",
}
ADJACENT = "Сначала установите выпуск 0.11–0.13 с его компонентом обновления."
MANUAL = "Для этого выпуска нужна ручная установка. Проверьте инструкции и резервную копию."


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
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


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


LOCKED = {"alembic.ini", "docker-compose.yml", "scripts/verify_update.py"}


def layout_digest(files):
    digest = hashlib.sha256()
    for name in sorted(files):
        if name in LOCKED or name.startswith("alembic/"):
            digest.update(name.encode() + b"\0" + hashlib.sha256(files[name]).digest())
    return digest.hexdigest()


def installed_layout(root):
    paths = [root / name for name in LOCKED]
    paths.extend(p for p in (root / "alembic").rglob("*")
                 if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
    require(not any(p.is_symlink() for p in paths), MANUAL)
    return layout_digest({p.relative_to(root).as_posix(): p.read_bytes().replace(b"\r\n", b"\n") for p in paths})


def verified_stage(archive, target, folder, root, *, current=None, plan=None):
    require(not update_plan.skips_revision(current, target), ADJACENT)
    files = trusted.verify_signed(archive, target)
    installed, candidate = installed_layout(root), layout_digest(files)
    if plan:
        require(plan == update_plan.migration(current, target)
                and installed in LAYOUT.values() and candidate == LAYOUT[plan["to_revision"]], MANUAL)
    elif current and installed in LAYOUT.values():
        # A previous image upgrade preserves the original host directory.
        # Match the running schema even when the host still contains 0.10.
        active = LAYOUT.get(update_plan.expected(current), installed)
        require(candidate == active and not update_plan.migration(current, target), MANUAL)
    else:
        require(candidate == installed, MANUAL)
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
from src.config import settings
if not (settings.database_use_postgres and settings.postgres_host == 'db' and settings.postgres_port == 5432
        and settings.postgres_db == 'mailagent' and settings.postgres_user == 'mailuser'):
    raise SystemExit(1)
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open('http://127.0.0.1:8000/login', timeout=5) as r:
    if r.status != 200:
        raise SystemExit(1)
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
        lines = [line.strip() for line in content.decode("utf8").splitlines()]
        for line in lines:
            require(not re.match(r"(?:export\s+)?(?:DOCKER_|BUILDX_|COMPOSE_(?!PROJECT_NAME=)|APP_ENV_FILE\b)", line))
        # Compose reads these again when switching images. A live container
        # alone does not establish which database the next image will open.
        for name, value in (("POSTGRES_USER", "mailuser"), ("POSTGRES_DB", "mailagent")):
            found = [line for line in lines if re.match(rf"(?:export\s+)?{name}\b", line)]
            require(not found or found == [f"{name}={value}"],
                    "Нужны стандартные имя базы и пользователь PostgreSQL из мастера Community.")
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
                                     "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMDATA", "TMP", "TEMP",
                                     "LANG", "XDG_RUNTIME_DIR", "USER", "COMSPEC"}}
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

    def run(self, *args, data=b"", timeout=45, output=None, stdin=None):
        result = subprocess.run([self.exe, *args], input=data if stdin is None else None, stdin=stdin,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                stdout=output if output is not None else subprocess.PIPE,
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

    def preflight(self, cid, *, destination=None):
        require(hashlib.sha256(self.config.read_bytes()).digest() == self.env_hash,
                "Настройки изменились. Перезапустите компонент обновления.")
        db = self.container("db")
        require(any(m["Type"] == "volume" and m["Name"] == self.project + "_postgres_data"
                    and m["Destination"] == "/var/lib/postgresql/data" for m in self.inspect(db, "Mounts")))
        pg = int(self.run("exec", db, "psql", "-U", "mailuser", "-d", "mailagent", "-Atc",
                          "SELECT pg_database_size(current_database())"))
        size = int(self.run("exec", cid, "du", "-sk", "/app/mail-storage", timeout=600).split()[0])
        require(shutil.disk_usage(destination or self.root).free > (size * 1024 + pg) * 2 + 512 * 1024 * 1024,
                "Недостаточно места для резервной копии и обновления.")
        return db

    def database_identity(self, db):
        require(self.identity() == self.installation and db == self.container("db"))
        labels = self.inspect(db, "Config.Labels")
        mounts = self.inspect(db, "Mounts")
        require(labels.get("com.docker.compose.project") == self.project
                and labels.get("com.docker.compose.service") == "db"
                and not self.inspect(db, "HostConfig.Privileged")
                and len(mounts) == 1 and mounts[0]["Type"] == "volume"
                and mounts[0]["Name"] == self.project + "_postgres_data"
                and mounts[0]["Destination"] == "/var/lib/postgresql/data")
        value = self.run("exec", db, "psql", "-X", "-w", "-U", "mailuser", "-d", "mailagent", "-Atc",
                         "SELECT system_identifier, oid FROM pg_catalog.pg_control_system(), pg_catalog.pg_database "
                         "WHERE datname=current_database()").strip()
        require(re.fullmatch(rb"[0-9]+\|[0-9]+", value))
        return hashlib.sha256(value).hexdigest()

    def stop_app(self):
        require(self.identity() == self.installation)
        self.run(*self.compose, "stop", "-t", "90", "app", timeout=120)

    def snapshot(self, db, image, path):
        require(self.identity() == self.installation)
        self.stop_app()
        require(hashlib.sha256(self.config.read_bytes()).digest() == self.env_hash)
        with (path / ".env").open("xb") as out:
            out.write(self.config.read_bytes())
            out.flush()
            os.fsync(out.fileno())
        with (path / "database.dump").open("xb") as out:
            self.run("exec", db, "pg_dump", "-Fc", "-U", "mailuser", "mailagent", output=out, timeout=3600)
            os.fsync(out.fileno())
        with (path / "database.dump").open("rb") as dump:
            require(dump.read(5) == b"PGDMP")
        with (path / "archive.tar").open("xb") as out:
            self.run("run", "--rm", "--network=none", "--read-only", "--mount",
                     "type=volume,source=" + self.volume + ",target=/archive,readonly",
                     "--entrypoint", "tar", image, "-C", "/archive", "-cf", "-", ".", output=out, timeout=7200)
            os.fsync(out.fileno())
        require((path / "archive.tar").stat().st_size >= 1024)

    def backup(self, db, image, path):
        # An upgrade keeps the old container stopped until the image switch.
        self.snapshot(db, image, path)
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


def verify_backup(path, env_hash):
    error = "Не удалось подтвердить целостность резервной копии."
    expected = json.loads((path / "checksums.json").read_bytes())
    require(set(expected) == {".env", "database.dump", "archive.tar"}
            and expected[".env"] == env_hash.hex(), error)
    for name in expected:
        item = path / name
        require(item.is_file() and not item.is_symlink(), error)
        with item.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == expected[name], error)


def valid_request(raw, current, lease, accepted):
    if not raw or len(raw) > 1024:
        return None
    try:
        job = json.loads(raw)
        if not isinstance(job, dict):
            return None
        keys = {"action", "current", "version", "channel", "lease", "id", "updated_at"}
        if set(job) != keys and not (set(job) == keys | {"migration"} and job["migration"] is True):
            return None
        if not all(isinstance(job[key], str) for key in keys):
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


def _helper_version():
    return trusted.version((ROOT / "src/__init__.py").read_bytes().replace(b"\r\n", b"\n"))


def _journal_prefix(plan):
    if not plan:
        return ""
    return "schema-sync-v1:" if update_plan.SYNC in plan.values() else "schema-v1:"


class Supervisor:
    def __init__(self, docker, folder, *, allow_legacy_migration=False, allow_sync_migration=False):
        self.docker = docker
        self.allow_legacy_migration = allow_legacy_migration
        self.allow_sync_migration = allow_sync_migration
        self.folder = folder
        self.state = folder / "state.json"
        self.journal = folder / "transaction.json"
        self.data = json.loads(self.state.read_bytes()) if self.state.is_file() else {"history": []}
        self.lease = uuid.uuid4().hex
        self.cid = None

    def previous(self):
        return self.data.get("sync_previous") or self.data.get("migration_previous") or self.data.get("previous")

    def remember(self, previous, image):
        # A legacy helper must never offer an image-only rollback across revisions.
        self.data.pop("migration_previous", None)
        self.data.pop("sync_previous", None)
        if previous and "revision" in previous:
            key = "sync_previous" if previous["revision"] == update_plan.NEW else "migration_previous"
            self.data[key] = previous
            previous = None
        self.data.update(previous=previous, running_image=image)

    def publish(self):
        previous = self.previous()
        payload = dict(current=self.current, lease=self.lease, heartbeat=now(), migration_supported=True,
                       sync_migration_supported=True,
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

    def migration_db(self, record):
        db = self.docker.container("db")
        require(self.docker.database_identity(db) == record["database"],
                "База данных изменилась. Проверьте проект и том PostgreSQL перед продолжением.")
        return db

    def finalize(self, record):
        if record.get("migration"):
            schema.cleanup(self.docker, self.migration_db(record), record["txid"])
        self.journal.unlink()

    def recover(self):
        old = json.loads(self.journal.read_bytes())
        prefix = _journal_prefix(old.get("migration"))
        require(old["identity"] == prefix + self.docker.identity() == prefix + self.docker.installation,
                "Изменился проект, конфигурация или Docker. Проверьте прежнюю установку перед восстановлением.")
        self.data = json.loads(self.state.read_bytes())
        if self.data.get("active") != old["id"]:
            # The terminal state was durably recorded before interruption.
            require(self.data.get("accepted") == old["id"] and self.data["job"]["phase"] in ("completed", "recovered"))
            self.finalize(old)
            return
        self.cid = None
        if old.get("migration"):
            self.data["job"].setdefault("interrupted_at", self.data["job"].get("phase"))
        # An interrupted backup may have filled the disk. Logging must not
        # prevent the previous service from being started.
        with contextlib.suppress(OSError):
            self.report("restore", "Восстанавливаем прежнюю версию…")
        plan = old.get("migration")
        if plan:
            require(plan == update_plan.migration(old["version"], self.data["job"]["version"]), MANUAL)
            db = self.migration_db(old)
            if old.get("transition_started"):
                self.docker.stop_app()
                with contextlib.suppress(OSError):
                    self.report("restore", "Возвращаем прежнюю структуру базы и версию приложения…")
                schema.transition(self.docker, db, plan["from_revision"], plan["to_revision"],
                                  old["txid"], recover=True)
            require(schema.revision(self.docker, db) == plan["from_revision"], MANUAL)
        self.docker.switch(old["image"])
        self.cid = self.docker.check(old["version"], old["image"])
        self.current = old["version"]
        self.remember(old["previous"], old["image"])
        message = "Обновление прервано. Восстановлена версия " + self.current + "."
        if plan:
            stage = {"backup": "Не завершено резервное копирование.", "rehearsal": "Не пройдена проверка копии.",
                     "migrate": "Миграция прервана.", "rollback_schema": "Откат базы прерван.",
                     "switch": "Не завершено переключение.", "health": "Не подтверждён запуск новой версии."}
            why = stage.get(self.data["job"].get("interrupted_at"), "Операция прервана.")
            message = why + " Восстановлена версия " + self.current + " с прежней схемой базы."
        self.report("recovered", message, terminal=True)
        self.finalize(old)

    def connect(self):
        if self.journal.exists():
            self.recover()
        self.cid, self.current, image = self.docker.live()
        if self.current not in ("0.9.0", "0.10.0"):
            self.allow_legacy_migration = False
        if update_plan.expected(self.current) != update_plan.NEW:
            self.allow_sync_migration = False
        if self.data.get("running_image") != image:
            self.data.pop("previous", None)
            self.data.pop("migration_previous", None)
            self.data.pop("sync_previous", None)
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
                message = str(exc) if isinstance(exc, (Stop, catalog.CatalogError, schema.SchemaError)) else {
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
        previous = self.previous()
        require(not update_plan.skips_revision(current, target), ADJACENT)
        plan = update_plan.migration(current, target)
        if plan:
            require((job["action"] == "install") == (plan["direction"] == "upgrade"), MANUAL)
            # 0.9 and 0.10 can only confirm the target. That old intent is
            # accepted once with a local opt-in for this exact helper release.
            if current in ("0.9.0", "0.10.0"):
                # The old panel cannot grant migration consent, even if a
                # newer-looking request appears on the shared volume.
                require(self.allow_legacy_migration and job["action"] == "install"
                        and target == _helper_version(),
                        "Для первого перехода запустите новый компонент с разрешением на миграцию.")
                self.allow_legacy_migration = False
            elif plan["to_revision"] == update_plan.SYNC:
                # The 0.11–0.13 panels don't know about this migration.
                # Never accept a consent flag supplied by their shared volume.
                require(self.allow_sync_migration and job["action"] == "install"
                        and target == _helper_version(),
                        "Запустите компонент целевой версии с --project-here --allow-sync-migration.")
                self.allow_sync_migration = False
            else:
                require(job.get("migration") is True, "Подтвердите изменение структуры базы в панели.")
            self.data["job"]["migration"] = plan
        else:
            require("migration" not in job, MANUAL)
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
                verified_stage(archive, target, stage, self.docker.root, current=current, plan=plan)
                self.report("build", "Собираем новый образ. Почта пока доступна…")
                image = self.docker.build(stage, self.docker.project + "-candidate:" + job["id"])
        else:
            require(previous and previous["version"] == target and target != current
                    and self.data.get("running_image") == old_image, "Копия этой версии недоступна.")
            image = previous["image"]
            require(self.docker.inspect(image, "Id") == image)
            if plan:
                require(previous.get("revision") == plan["to_revision"]
                        and installed_layout(self.docker.root) in LAYOUT.values(), MANUAL)
        self.report("backup", "Проверяем свободное место перед резервным копированием…")
        db = self.docker.preflight(cid)
        record = dict(id=job["id"], image=old_image, version=current, previous=previous,
                      identity=self.docker.installation)
        if plan:
            # A pre-migration helper compares the identity literally. It must
            # refuse this journal, even if launched in the same project.
            record.update(migration=plan, database=self.docker.database_identity(db), txid=uuid.uuid4().hex,
                          identity=_journal_prefix(plan) + self.docker.installation)
            if job["action"] == "rollback":
                require(previous.get("database") == record["database"],
                        "Резервная версия связана с другой базой. Проверьте проект PostgreSQL.")
            require(schema.revision(self.docker, db) == plan["from_revision"], MANUAL)
            schema.preflight(self.docker, db)
        require(self.docker.live() == (cid, current, old_image))
        backup = private(self.folder / "backups") / uuid.uuid4().hex
        backup.mkdir(mode=0o700)
        self.docker.run("image", "tag", old_image, self.docker.project + "-previous:" + backup.name)
        self.report("backup", "Сохраняем базу, архив и настройки. Панель временно отключится…")
        require(self.docker.identity() == self.docker.installation)
        save(self.journal, record)
        self.cid = None
        self.docker.backup(db, old_image, backup)
        if plan:
            self.report("rehearsal", "Восстанавливаем копию отдельно и проверяем переход в обе стороны…")
            verify_backup(backup, self.docker.env_hash)
            db = self.migration_db(record)
            before, after = plan["from_revision"], plan["to_revision"]
            schema.rehearse(self.docker, db, backup, before, after, record["txid"])
            self.data["job"]["rehearsed"] = True
            self.report("migrate" if plan["direction"] == "upgrade" else "rollback_schema",
                        "Применяем проверенное изменение базы…")
            db = self.migration_db(record)
            require(schema.revision(self.docker, db) == before, MANUAL)
            record.update(transition_started=True)
            save(self.journal, record)
            schema.transition(self.docker, db, before, after, record["txid"])
            require(schema.revision(self.docker, db) == after, MANUAL)
        self.report("switch", "Запускаем версию " + target + "…")
        self.docker.switch(image)
        self.report("health", "Проверяем запуск и версию панели…")
        self.cid = self.docker.check(target, image)
        if plan:
            require(schema.revision(self.docker, self.migration_db(record)) == plan["to_revision"], MANUAL)
        self.current = target
        prior = {"version": current, "image": old_image}
        if plan:
            # Returning to the new schema requires another signed install.
            prior = (dict(prior, revision=plan["from_revision"], database=record["database"])
                     if plan["direction"] == "upgrade" else None)
        self.remember(prior, image)
        self.report("completed", "Запущена версия " + target + ".", terminal=True)
        self.finalize(record)


def main():
    args = sys.argv[1:]
    if (not sys.flags.isolated or sys.version_info < (3, 11)
            or args not in ([], ["--project-here"], ["--project-here", "--allow-flag-migration"],
                            ["--project-here", "--allow-sync-migration"])):
        raise SystemExit("Используйте Python 3.11+ и команду python -I -B scripts/community_updater.py")
    if os.name == "posix":
        os.umask(0o077)
    try:
        root = Path.cwd().resolve() if args else ROOT
        if args:
            require(installed_layout(root) in LAYOUT.values(), MANUAL)
        folder = private(root / ".community-updater")
        with exclusive(folder):
            agent = Supervisor(Docker(root), folder, allow_legacy_migration="--allow-flag-migration" in args,
                               allow_sync_migration="--allow-sync-migration" in args)
            agent.connect()
            if agent.allow_legacy_migration or agent.allow_sync_migration:
                target = _helper_version()
                print("Разрешён один переход базы для версии " + target + ". Подтвердите установку в панели.", flush=True)
            print("Компонент обновления запущен. Для выхода нажмите Ctrl+C.", flush=True)
            while True:
                time.sleep(8)
                agent.tick()
    except KeyboardInterrupt:
        return
    except (Exception, SystemExit) as exc:
        message = str(exc) if isinstance(exc, (Stop, schema.SchemaError)) else (
            "Компонент остановлен. Проверьте локальный Docker, права и наличие другого процесса. "
            "Для восстановления повторите запуск из прежнего каталога.")
        raise SystemExit(message) from None


if __name__ == "__main__":
    main()
