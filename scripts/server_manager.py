"""Loopback-only desktop manager. No Docker socket or management routes in the mail app."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import webbrowser

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import community_updater as updater  # noqa: E402
import backup_service as backups  # noqa: E402
from server_control import Control  # noqa: E402

ASSETS = {
    "/": ("text/html; charset=utf-8", HERE / "manager/index.html"),
    "/manager.css": ("text/css; charset=utf-8", HERE / "manager/manager.css"),
    "/manager.js": ("text/javascript; charset=utf-8", HERE / "manager/manager.js"),
    "/logo.svg": ("image/svg+xml", ROOT / "static/mail-logo.svg"),
    "/app.svg": ("image/svg+xml", ROOT / "static/mail-bird.svg"),
}
UNAVAILABLE = "Не удалось проверить сервер. Проверьте Docker и папку установки."
UPDATE_ERROR = "Компонент обновлений недоступен. Проверьте сервер и закройте другие компоненты обновлений."
# https://fetch.spec.whatwg.org/#port-blocking (only ports >= 1024)
BLOCKED_PORTS = {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566,
                 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}
PICKER = """
from tkinter import Tk, filedialog
import sys
root = Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
    if sys.argv[1] == "verify":
        path = filedialog.askopenfilename(title="Выберите ZIP выпуска Community", parent=root,
                                         filetypes=[("Community", "*.zip")])
    elif sys.argv[1] == "backup_export":
        path = filedialog.asksaveasfilename(title="Сохраните ключ отдельно от резервных копий", parent=root,
                                           initialfile="Community-Recovery.key", defaultextension=".key",
                                           filetypes=[("Ключ проверки Community", "*.key")])
    elif sys.argv[1] == "restore_key":
        path = filedialog.askopenfilename(title="Выберите сохранённый ключ проверки", parent=root,
                                         filetypes=[("Ключ проверки Community", "*.key")])
    else:
        title = {"backup_pick": "Где хранить резервные копии", "restore_pick": "Папка конкретной копии Community"}
        path = filedialog.askdirectory(title=title.get(sys.argv[1], "Папка установленного сервера Community"),
                                       parent=root, mustexist=True)
    sys.stdout.buffer.write(path.encode("utf8"))
finally:
    root.destroy()
"""


def pick(action):
    # Keep Tk on its own main thread. The browser cannot supply a path.
    result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", PICKER, action],
                            capture_output=True, check=True, timeout=300,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not result.stdout:
        return None
    path = Path(result.stdout.decode("utf8"))
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError
    if action == "backup_export":
        return path.parent.resolve(strict=True) / path.name
    if action in ("restore_key", "backup_pick", "restore_pick") and path.resolve(strict=True) != path:
        raise ValueError
    return path.resolve(strict=True)


def verify_copy(archive):
    version = updater.trusted.version((ROOT / "src/__init__.py").read_bytes().replace(b"\r\n", b"\n"))
    files = updater.trusted.verify_signed(archive, version)
    for name, data in files.items():
        path = ROOT / name
        if path.resolve(strict=True) != path or path.read_bytes() != data:
            raise ValueError


class Updates:
    """Hold the same exclusive lock as the CLI for the whole helper lifetime."""

    def __init__(self):
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.failed = threading.Event()
        self.worker = None

    def serve(self, control):
        try:
            folder = updater.private(control.root / ".community-updater")
            with updater.exclusive(folder):
                docker = control.validated_docker()
                service = updater.Supervisor(docker, folder)
                service.connect()
                self.ready.set()
                while not self.stop.wait(8):
                    service.tick()
                    # The manager's updater owns worker.lock for this entire loop.
                    # Check the schedule here as well, never alongside an update.
                    try:
                        backups.Library(control.root).due(caller_locked=True)
                    except Exception:
                        pass
        except (Exception, SystemExit):
            self.failed.set()
        finally:
            self.ready.set()

    def start(self, control):
        self.worker = threading.Thread(target=self.serve, args=(control,), daemon=False)
        self.worker.start()
        self.ready.wait()
        if self.failed.is_set():
            raise updater.Stop(UPDATE_ERROR)

    def close(self):
        self.stop.set()
        if self.worker:
            # Never interrupt an in-flight backup, image switch or rollback.
            self.worker.join()


class Manager:
    def __init__(self, root=ROOT):
        self.control = Control(root)
        self.backups = backups.Desktop(root)
        self.progress = ""
        self.lock = threading.Lock()
        self.busy = None
        self.closed = False
        self.seen = time.monotonic()
        self.updates = None
        self.picker = importlib.util.find_spec("tkinter") is not None
        self.view = dict(state="offline", port=None, version=None, setup=False, actions=[], message="")
        self.checked = None
        self.verified = False
        self.unread = False
        self.archive = None
        self.verification_failed = False

    def _snapshot(self):
        view = dict(self.view, busy=self.busy, progress=self.progress, updates=self.updates is not None, verified=self.verified,
                    folder=self.control.root.name, closed=self.closed)
        if self.updates:
            view["actions"] = ["updates_off"]
            view.pop("backups", None)
        elif self.backups.preview:
            view["actions"] = ["restore_confirm", "restore_cancel"]
        elif view["state"] == "running" and not view["setup"]:
            view["actions"] = [*view["actions"], "updates_on"]
        elif self.picker and (view["state"] in ("blocked", "offline") or "install" in view["actions"]):
            view["actions"] = [*view["actions"], "choose"]
            if view["state"] == "fresh":
                view["actions"].append("verify")
                if self.verification_failed:
                    view["actions"] = [item for item in view["actions"] if item not in ("install", "restore_pick")]
                    view["error"] = "Сначала повторите проверку подписи с исправленным комплектом файлов."
        return view

    def _update(self, action, port):
        if action in ("install", "restore_confirm") and port in BLOCKED_PORTS:
            raise updater.Stop("Браузер блокирует этот порт. Выберите другой, например 8000.")
        if action == "verify" or (action in ("install", "restore_confirm") and self.archive):
            try:
                self.verified = False
                archive = pick("verify") if action == "verify" else self.archive
                if archive:
                    verify_copy(archive)
                    self.archive = archive
                    self.verification_failed = False
                    self.verified = True
            except Exception:
                self.backups.preview = None
                self.verification_failed = True
                return dict(self.control.status(), error=True, message=(
                    "Проверка не пройдена. Не запускайте установку. Проверьте ZIP, оба файла SHA256SUMS, "
                    "OpenSSH и содержимое распакованной папки."))
            if action == "verify":
                return self.control.status()
        if action in backups.ACTIONS:
            self.backups.perform(action, self.fields, pick, self._progress)
        elif action == "choose":
            try:
                root = pick("choose")
                if root:
                    if not root.is_dir() or not (root / ".env").is_file():
                        raise ValueError
                    candidate = Control(root)
                    result = candidate.status()
                    if result["state"] not in ("running", "stopped", "partial") and "updates_on" not in result["actions"]:
                        raise ValueError
                    self.control = candidate
                    self.backups = backups.Desktop(root)
                    self.verified = False
                    return result
            except Exception:
                raise updater.Stop("Выберите исходную папку установленного сервера с рабочей конфигурацией Docker.") from None
        elif action == "updates_on":
            helper = Updates()
            helper.start(self.control)
            self.updates = helper
        elif action == "updates_off":
            self.updates.close()
            self.updates = None
        elif action == "status" and not self.updates:
            lib = self.backups.home
            if lib.interrupted.exists():
                try:
                    lib.control._layout()
                    with updater.exclusive(updater.private(lib.folder)):
                        lib.recover()
                except (BlockingIOError, PermissionError):
                    # A second manager may be actively copying. Do not start
                    # the app until the active worker releases worker.lock.
                    return dict(self.view, state="partial", actions=[], message=backups.BUSY, error=True)
                except Exception:
                    return dict(self.control.status(), message=backups.START_ERROR, error=True)
        elif action != "status":
            return self.control.perform(action, port)
        return self.control.status()

    def _progress(self, message):
        with self.lock:
            self.progress = message

    def _run(self, action, port=None):
        try:
            result = self._update(action, port)
            if not self.updates:
                result = self.backups.decorate(result, self.picker, not self.verification_failed)
        except (Exception, SystemExit) as exc:
            result = dict(self.view, message=str(exc) if isinstance(exc, updater.Stop) else UNAVAILABLE, error=True)
        code = result.pop("code", None)
        if result.get("error"):
            result["error"] = result["message"]
        with self.lock:
            self.view = result
            self.progress = ""
            self.busy = None
            self.checked = time.monotonic()
            self.unread = action != "code"
            data = self._snapshot()
            # Never retain an installation code for a subsequent status request.
            if action == "code" and code and data["setup"]:
                data["code"] = code
            return data

    def request(self, action, port=None, fields=None):
        with self.lock:
            self.seen = time.monotonic()
            if self.closed or self.busy:
                return self._snapshot()
            if self.updates and self.updates.failed.is_set():
                self.updates.close()
                self.updates = None
                self.view.update(error=UPDATE_ERROR, message=UPDATE_ERROR)
                self.checked = self.seen
            if action == "status":
                if self.unread or (self.checked is not None and self.seen - self.checked < 2):
                    self.unread = False
                    return self._snapshot()
            elif action == "close":
                self.closed = True
                return dict(self._snapshot(), actions=[])
            elif action not in self._snapshot()["actions"]:
                return dict(self._snapshot(), error="Действие недоступно. Проверьте состояние сервера.")
            self.busy = action
            self.fields = fields or {}
            if action != "code":
                self.view.pop("error", None)
                threading.Thread(target=self._run, args=(action, port), daemon=False).start()
                return self._snapshot()
        return self._run("code")

    def expired(self):
        with self.lock:
            if not self.busy and time.monotonic() - self.seen > 600:
                self.closed = True
            return self.closed


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def respond(self, status, body=b"", content_type="text/plain"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; form-action 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get_all("Host") != [self.server.host]:
            return self.respond(403)
        if self.path not in ASSETS:
            return self.respond(404)
        kind, path = ASSETS[self.path]
        self.respond(200, path.read_bytes(), kind)

    def do_POST(self):
        headers = self.headers
        token = headers.get_all("X-Manager-Token", [])
        if (self.path != "/api" or headers.get_all("Host") != [self.server.host]
                or headers.get_all("Origin") != ["http://" + self.server.host]
                or headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                or len(token) != 1 or not token[0].isascii() or not hmac.compare_digest(token[0], self.server.token)):
            return self.respond(403)
        lengths = headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in headers or len(lengths) != 1 or len(lengths[0]) > 4
                or not lengths[0].isascii() or not lengths[0].isdigit() or not 1 <= int(lengths[0]) <= 512
                or headers.get_content_type() != "application/json"):
            return self.respond(400)
        try:
            raw = self.rfile.read(int(lengths[0]))
            data = json.loads(raw.decode("utf8"))
            if not isinstance(data, dict) or not isinstance(data.get("action"), str):
                raise ValueError
            action = data["action"]
            fields = None
            if action == "install":
                if set(data) != {"action", "port"} or type(data["port"]) is not int or not 1024 <= data["port"] <= 65535:
                    raise ValueError
            elif action in backups.ACTIONS:
                fields = backups.arguments(action, data)
            elif set(data) != {"action"}:
                raise ValueError
        except ValueError:
            return self.respond(400)
        result = self.server.manager.request(action, data.get("port"), fields)
        self.respond(200, json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")


class Server(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, manager):
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.manager = manager
        self.timeout = 0.5

    def handle_error(self, request, client_address):
        # A browser disconnect must never send a traceback to a log or to the client.
        pass


def main():
    if not sys.flags.isolated or sys.version_info < (3, 11) or len(sys.argv) != 1:
        return 1
    if os.name == "posix":
        os.umask(0o077)
    manager = Manager()
    with Server(manager) as server:
        url = f"http://{server.host}/#{server.token}"
        try:
            if not webbrowser.open_new_tab(url):
                return 1
            while not manager.expired():
                server.handle_request()
        finally:
            if manager.updates:
                manager.updates.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
