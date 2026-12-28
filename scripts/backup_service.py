"""Desktop-only Community backups. No network listener, mail credentials or host paths in the panel."""
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import backup_restore
import backup_store as store
import community_updater as updater
from community_updater import require, Stop
import server_control as host

HEX = re.compile("[0-9a-f]{32}")
CLOCK = re.compile("(?:[01][0-9]|2[0-3]):[0-5][0-9]")
CONFIG_ERROR = "Проверьте параметры резервного копирования и права на папку сервера."
DEST_ERROR = "Хранилище недоступно или изменилось. Подключите прежний диск или выберите папку заново."
BUSY = "Другая операция с сервером ещё выполняется. Дождитесь её завершения."
INTERRUPTED = "Копирование прервано. Проверьте запуск почты и повторите создание копии."
START_ERROR = "Не удалось возобновить работу почты после копирования. Проверьте Docker и нажмите «Запустить сервер»."
COPY_ERROR = "Копия не создана. Проверьте Docker, свободное место и доступ к хранилищу."
NOT_READY = "Запустите настроенный сервер той же версии, что и менеджер."
PREVIEW_ERROR = "Заново выберите папку копии и файл ключа проверки."
VERSION_ERROR = "Для восстановления откройте чистый комплект Community той же версии, что и копия."
BASE = {"frequency": "off", "time": "03:00", "day": 0}
RESTORE_ACTIONS = {"restore_pick", "restore_confirm", "restore_cancel"}
ACTIONS = RESTORE_ACTIONS | {"backup_pick", "backup_default", "backup_now", "backup_verify",
                            "backup_export", "backup_schedule", "backup_refresh"}


def valid_schedule(data):
    return (data.get("frequency") in ("off", "daily", "weekly")
            and isinstance(data.get("time"), str) and CLOCK.fullmatch(data["time"])
            and type(data.get("day")) is int and 0 <= data["day"] <= 6)


def arguments(action, data):
    if action == "backup_schedule":
        good = set(data) == {"action", *BASE} and valid_schedule(data)
    elif action == "backup_verify":
        good = set(data) == {"action", "id"} and isinstance(data["id"], str) and HEX.fullmatch(data["id"])
    elif action == "restore_confirm":
        good = (set(data) == {"action", "token", "port"} and isinstance(data["token"], str)
                and HEX.fullmatch(data["token"]) and type(data["port"]) is int and 1024 <= data["port"] <= 65535)
    else:
        good = set(data) == {"action"}
    if not good:
        raise ValueError
    return {k: v for k, v in data.items() if k != "action"}


def next_run(settings, now):
    """Wall clock on the Docker host. Never repeat a local date across a DST fold."""
    if settings["frequency"] == "off":
        return None
    local = datetime.fromtimestamp(now)
    hour, minute = map(int, settings["time"].split(":"))
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    weekly = settings["frequency"] == "weekly"
    if weekly:
        target += timedelta(days=(settings["day"] - local.weekday()) % 7)
    if target.timestamp() <= now:
        target += timedelta(days=7 if weekly else 1)
    return int(target.timestamp())


def read(path, default=None):
    if not os.path.lexists(path):
        return default
    host.regular(path)
    require(path.stat().st_size <= 65536, CONFIG_ERROR)
    result = json.loads(path.read_bytes())
    require(isinstance(result, dict), CONFIG_ERROR)
    return result


def stamp(path):
    item = path.lstat()
    require(stat.S_ISDIR(item.st_mode) and not getattr(item, "st_reparse_tag", 0)
            and path.is_absolute() and not path.drive.startswith("\\\\")
            and path.resolve(strict=True) == path, DEST_ERROR)
    return [item.st_dev, item.st_ino]


def fingerprint(path):
    file = path / "manifest.json"
    host.regular(file)
    require(file.stat().st_size <= 4096, PREVIEW_ERROR)
    return hashlib.sha256(file.read_bytes()).digest()


def inside_backup(path):
    return any(p.name.startswith("Community-backups-") or
               (HEX.fullmatch(p.name) and os.path.lexists(p / "manifest.json"))
               for p in (path, *path.parents))


class Library:
    def __init__(self, root):
        self.control = host.Control(root)
        self.root = self.control.root
        self.folder = self.root / ".community-updater"
        self.config = self.folder / "backups.json"
        self.interrupted = self.folder / "backup-active.json"
        self.beat = self.folder / "backup-worker.json"

    def settings(self):
        if os.path.lexists(self.folder):
            updater.private(self.folder)
        data = read(self.config, {**BASE, "next": None})
        require(valid_schedule(data)
                and (data["next"] is None if data["frequency"] == "off" else type(data["next"]) is int),
                CONFIG_ERROR)
        return data

    def storage(self, data, *, create=False):
        if "path" in data:
            path = Path(data["path"])
            try:
                require(path.name == "Community-backups-" + host.configuration(self.root)["COMPOSE_PROJECT_NAME"]
                        and not path.is_relative_to(self.root) and stamp(path) == data["device"], DEST_ERROR)
            except OSError:
                raise Stop(DEST_ERROR) from None
            return path
        path = self.folder / "copies"
        if create:
            return updater.private(path)
        return path

    def key(self, data):
        # Never silently replace a lost key with a different one.
        new = "keyId" not in data
        if new and not os.path.lexists(self.folder / "backup.key"):
            for base in {self.folder / "copies", self.storage(data)}:
                if os.path.lexists(base):
                    stamp(base)
                    require(not any(HEX.fullmatch(p.name) for p in base.iterdir()), store.BAD_KEY)
        secret = store.key(self.folder, create=new)
        digest = hashlib.sha256(secret).hexdigest()
        if "keyId" not in data:
            data["keyId"] = digest
            updater.save(self.config, data)
        require(data["keyId"] == digest, "Не совпадает ключ проверки резервных копий.")
        return secret

    def change_destination(self, data, parent):
        if parent is None:
            data.pop("path", None)
            data.pop("device", None)
        else:
            stamp(parent)
            require(not parent.is_relative_to(self.root) and not inside_backup(parent),
                    "Выберите папку вне каталогов установки и существующих копий.")
            project = host.configuration(self.root)["COMPOSE_PROJECT_NAME"]
            dest = updater.private(parent / ("Community-backups-" + project))
            data.update(path=str(dest), device=stamp(dest))
        updater.save(self.config, data)

    def verify(self, data, entry):
        require(isinstance(entry, str) and HEX.fullmatch(entry), PREVIEW_ERROR)
        checked = data.setdefault("checks", {})
        try:
            row = store.verify(self.storage(data) / entry, self.key(data))
            require(row["id"] == entry, PREVIEW_ERROR)
            checked[entry] = int(time.time())
        except Exception:
            checked[entry] = -1
            raise
        finally:
            data["checks"] = dict(list(checked.items())[-150:])
            updater.save(self.config, data)

    def view(self, picker, mode):
        data = {**BASE, "next": None}
        result = dict(mode=mode, location="", custom=False, picker=picker, active=False,
                      items=[], keySaved=False, preview=None, last=None, message="", error=False)
        if mode == "installed":
            try:
                data = self.settings()
                result.update(custom="path" in data, location=data.get("path", str(self.folder / "copies")),
                              keySaved=data.get("exported", False), last=data.get("last"))
                if data["frequency"] != "off":
                    result["active"] = self.active()
                base = self.storage(data)
                if "keyId" in data and os.path.lexists(base):
                    for row in store.catalog(base, store.key(self.folder)):
                        when = data.get("checks", {}).get(row["id"])
                        row["checked"] = when if when and when > 0 else None
                        row["valid"] = row["valid"] and when != -1
                        result["items"].append(row)
            except Stop as exc:
                result.update(message=str(exc), error=True)
            except Exception:
                result.update(message=DEST_ERROR, error=True)
        scheduled = data["next"]
        if scheduled is not None:
            scheduled = max(scheduled, data.get("retry", 0))
        return dict(result, **{k: data[k] for k in BASE}, next=scheduled)

    def active(self):
        beat = read(self.beat, {})
        return 0 <= time.time() - beat.get("at", 0) <= 90

    def schedule(self, data, fields):
        require(set(fields) == set(BASE) and valid_schedule(fields), CONFIG_ERROR)
        if fields["frequency"] != "off":
            self.storage(data, create=True)
            self.key(data)
        if fields != {k: data[k] for k in BASE}:
            data.update(fields, next=next_run(fields, time.time()), retry=0)
        updater.save(self.config, data)

    def recover(self):
        """Restart only the exact container we stopped in this installation, under worker.lock."""
        if not self.interrupted.exists():
            return
        record = read(self.interrupted)
        _, docker, found = self.control._existing()
        cid = record["app"]
        require(docker.installation == record["installation"] and "app" in found and "db" in found
                and found["app"][0] == cid and docker.inspect(cid, "Image") == record["image"], START_ERROR)
        if found["app"][1] == "exited" and found["db"][1] == "running":
            docker.run("start", cid)
        require(found["db"][1] == "running", START_ERROR)
        self._wait_ready(docker, record)
        self.interrupted.unlink()
        data = self.settings()
        data.update(last=dict(at=int(time.time()), ok=False, message=INTERRUPTED))
        updater.save(self.config, data)

    @staticmethod
    def _wait_ready(docker, record):
        timeout = time.monotonic() + 120
        while docker.inspect(record["app"], "State.Health.Status") != "healthy":
            require(time.monotonic() < timeout, START_ERROR)
            time.sleep(2)
        require(docker.check(record["version"], record["image"]) == record["app"], START_ERROR)

    def capture(self, data, reason, progress):
        progress("Проверяем сервер и свободное место…")
        state, docker, found, _ = self.control._snapshot()
        require(state["state"] == "running" and not state["setup"], NOT_READY)
        cid, version, image = docker.live()
        require(found["app"][0] == cid and version == updater._helper_version(), NOT_READY)
        backup_restore.validate_settings(self.root)
        dest = self.storage(data, create=True)
        db = docker.preflight(cid, destination=dest)
        require(found["db"][0] == db, NOT_READY)
        docker.database_identity(db)
        secret = self.key(data)
        with store.stage(dest) as tmp:
            progress("Копируем PostgreSQL, почтовый архив и настройки. Почта временно приостановлена…")
            record = dict(installation=docker.installation, app=cid, image=image, version=version)
            updater.save(self.interrupted, record)
            try:
                docker.snapshot(db, image, tmp)
            finally:
                progress("Возобновляем работу почты…")
                try:
                    require(docker.identity() == docker.installation, START_ERROR)
                    if docker.inspect(cid, "State.Status") == "exited":
                        docker.run("start", cid)
                    self._wait_ready(docker, record)
                    self.interrupted.unlink()
                except Exception:
                    raise Stop(START_ERROR) from None
            progress("Сверяем контрольные суммы и структуру архива…")
            require(self.storage(data) == dest, DEST_ERROR)
            store.checksums(tmp)
            backup_restore.validate_settings(tmp)
            return store.publish(tmp, secret, version, reason)

    def create(self, data, reason, progress=lambda _: None):
        error = None
        try:
            row = self.capture(data, reason, progress)
            checked = data.setdefault("checks", {})
            checked[row["id"]] = int(time.time())
            data["checks"] = dict(list(checked.items())[-150:])
        except Exception as exc:
            error = str(exc) if isinstance(exc, Stop) else COPY_ERROR
        now = int(time.time())
        data["last"] = dict(at=now, ok=not error, message=error or "Копия создана и проверена.")
        if reason == "scheduled":
            if error:
                data["retry"] = now + 1800
            else:
                data.update(next=next_run(data, now), retry=0)
        updater.save(self.config, data)
        if error:
            raise Stop(error)

    def due(self, caller_locked=False):
        """Check twice: a manual backup, upgrade or cancelled schedule may win the lock."""
        now = int(time.time())
        def ready(data):
            return data["next"] is not None and max(data["next"], data.get("retry", 0)) <= now
        if not ready(self.settings()):
            return
        if not caller_locked:
            with updater.exclusive(updater.private(self.folder)):
                return self.due(caller_locked=True)
        self.control._layout()
        require(not self.control.pending.exists() and not self.control.restoring.exists()
                and not self.control.restored.exists(), BUSY)
        self.recover()
        data = self.settings()
        if ready(data):
            self.create(data, "scheduled")


def spawn(root):
    # No permanent registration in the operating system. The child exits as
    # soon as the saved schedule is disabled. A second worker cannot take its lock.
    worker = Path(__file__).resolve().with_name("backup_worker.py")
    subprocess.Popen([sys.executable, "-I", "-B", str(worker), str(root)],
                     cwd=worker.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, start_new_session=os.name != "nt",
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


class Desktop:
    """Short-lived UI state. Keep paths, keys and restore selections off the wire."""
    def __init__(self, root):
        self.home = Library(root)
        self.preview = None
        self.message = ""
        self.error = False
        self.last_spawn = None

    def ensure_worker(self):
        lib = self.home
        now = time.monotonic()
        if (lib.config.exists() and lib.settings()["frequency"] != "off"
                and not lib.active() and (self.last_spawn is None or now - self.last_spawn > 60)):
            self.last_spawn = now
            spawn(lib.root)

    def decorate(self, view, picker, verified=True):
        if view.get("restored") or view.get("setup"):
            return view
        fresh = view["state"] == "fresh"
        if not fresh and view["state"] not in ("running", "stopped"):
            return view
        lib = self.home
        if not fresh:
            if view.get("version") and view["version"] != updater._helper_version():
                return view
            try:
                self.ensure_worker()
            except Exception:
                self.message, self.error = "Не удалось запустить расписание. Откройте менеджер повторно.", True
        box = lib.view(picker, "fresh" if fresh else "installed")
        if self.message and (self.error or not box["error"]):
            box.update(message=self.message, error=self.error)
        actions = list(view["actions"])
        if fresh:
            if self.preview:
                box["preview"] = self.preview[0]
                actions = ["restore_confirm", "restore_cancel"]
            elif picker and verified:
                actions.append("restore_pick")
        else:
            actions += ["backup_schedule", "backup_verify", "backup_refresh"]
            if picker:
                actions += ["backup_pick", "backup_export"]
            if box["custom"]:
                actions.append("backup_default")
            if view["state"] == "running":
                actions.append("backup_now")
        return dict(view, backups=box, actions=actions)

    def perform(self, action, fields, pick, progress):
        self.message, self.error = "", False
        try:
            if action == "restore_cancel":
                self.preview = None
                return
            if action == "restore_pick":
                self.select_copy(pick, progress)
                return
            # Never keep Docker's exclusive lock while the owner chooses a path.
            picked = None
            if action in ("backup_pick", "backup_export"):
                picked = pick(action)
                if picked is None:
                    return
            lib = self.home
            lib.control._layout()
            with updater.exclusive(updater.private(lib.folder)):
                if action == "restore_confirm":
                    self.restore(fields, progress)
                    return
                require(not any(p.exists() for p in (lib.control.pending, lib.control.restoring,
                                                     lib.control.restored)), BUSY)
                host.configuration(lib.root)
                lib.recover()
                data = lib.settings()
                if action == "backup_pick":
                    lib.change_destination(data, picked)
                    self.message = "Новые копии будут сохранены в выбранной папке."
                elif action == "backup_default":
                    lib.change_destination(data, None)
                    self.message = "Возвращена папка по умолчанию. Прежние копии не изменились."
                elif action == "backup_export":
                    require(not picked.is_relative_to(lib.root) and not inside_backup(picked.parent),
                            "Сохраните ключ отдельно от сервера и папок с копиями.")
                    store.export_key(lib.key(data), picked)
                    data["exported"] = True
                    updater.save(lib.config, data)
                    self.message = "Ключ проверки сохранён. Храните его отдельно от резервных копий."
                elif action == "backup_now":
                    lib.create(data, "manual", progress)
                    self.message = "Копия создана и проверена. Почта снова работает."
                elif action == "backup_verify":
                    progress("Проверяем подлинность и содержимое файлов…")
                    lib.verify(data, fields["id"])
                    self.message = "Проверка пройдена. Ключ и контрольные суммы совпадают."
                elif action == "backup_schedule":
                    lib.schedule(data, fields)
                    self.last_spawn = None
                    self.message = "Расписание выключено." if fields["frequency"] == "off" else "Расписание сохранено."
        except Stop as exc:
            self.message, self.error = str(exc), True
        except (BlockingIOError, PermissionError):
            self.message, self.error = BUSY, True
        except Exception:
            self.message, self.error = ("Операция не выполнена. Проверьте доступ к файлам, Docker и свободное место.",
                                        True)

    def select_copy(self, pick, progress):
        self.preview = None
        source = pick("restore_pick")
        if not source:
            return
        require(HEX.fullmatch(source.name) and not source.is_relative_to(self.home.root), PREVIEW_ERROR)
        key_file = pick("restore_key")
        if not key_file:
            return
        require(not key_file.is_relative_to(source) and not inside_backup(key_file.parent),
                "Выберите ключ из отдельного хранилища.")
        progress("Проверяем ключ, целостность файлов и версию…")
        secret = store.read_key(key_file)
        pinned = fingerprint(source)
        item = store.verify(source, secret)
        require(item["version"] == updater._helper_version(), VERSION_ERROR)
        backup_restore.validate_settings(source)
        info = dict(token=secrets.token_hex(16), **{k: item[k] for k in ("created", "bytes", "version")})
        self.preview = info, source, secret, pinned, time.monotonic()
        self.message = "Проверка пройдена. Подтвердите восстановление в новую установку."

    def restore(self, fields, progress):
        selected, self.preview = self.preview, None
        require(selected and secrets.compare_digest(selected[0]["token"], fields["token"])
                and time.monotonic() - selected[-1] < 600, PREVIEW_ERROR)
        info, source, secret, pinned, _ = selected
        root = self.home.root
        require(self.home.control._snapshot()[0]["state"] == "fresh", PREVIEW_ERROR)
        progress("Создаём защищённую временную копию и повторно сверяем файлы…")
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp).resolve(strict=True)
            require(shutil.disk_usage(parent).free >= info["bytes"] + 64 * 1024**2,
                    "Во временной папке недостаточно места для проверки копии.")
            with store.verified_copy(source, secret, parent) as copy:
                require(fingerprint(copy) == pinned, PREVIEW_ERROR)
                backup_restore.restore(root, copy, fields["port"], progress)
        self.message = "Восстановление завершено. Прежнюю установку можно отключить."
