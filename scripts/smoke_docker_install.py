"""Exercise the Linux installer from a clean Git export on a disposable CI runner."""

import errno
import os
from pathlib import Path
import pty
import re
import secrets
import select
import signal
import subprocess
import tarfile
import tempfile
import termios
import time

from smoke_compose import free_port, wait_until_ready


ROOT = Path(__file__).resolve().parents[1]


def install(root, env, answers, password, timeout):
    """Wait for each real prompt. Keep stdout and stderr private, including on failure."""
    deadline = time.monotonic() + timeout
    step = 0
    pending = b""
    master, slave = pty.openpty()
    try:
        termios.tcsetwinsize(slave, (36, 160))
        try:
            process = subprocess.Popen(
                ["sh", "install.sh"], cwd=root, env=env, stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                    stage = answers[step][0] if step < len(answers) else "installer exit"
                    raise TimeoutError(f"Timed out waiting for {stage}")
                try:
                    chunk = os.read(master, 8192)
                except OSError as exc:
                    if exc.errno != errno.EIO:  # Linux closes the last slave with EIO.
                        raise
                    break
                if not chunk:
                    break
                pending = pending[-2048:] + chunk
                if password.encode() in pending:
                    raise RuntimeError("The installer echoed the synthetic panel password")
                if step < len(answers):
                    prompt, reply = answers[step]
                    if prompt.encode() in pending:
                        os.write(master, (reply + "\n").encode())
                        pending = b""
                        step += 1
            status = process.wait(timeout=5)
            if step != len(answers):
                raise RuntimeError(f"Installer exited ({status}) before {answers[step][0]}")
            return status
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
    finally:
        os.close(master)


def cleanup(root, env, password):
    config = root / ".env"
    if not config.is_file() or config.is_symlink():
        return
    data = config.read_text(encoding="utf-8").splitlines()
    projects = [line.partition("=")[2] for line in data if line.startswith("COMPOSE_PROJECT_NAME=")]
    if (len(projects) != 1 or not re.fullmatch("mail-[0-9a-f]{16}", projects[0])
            or f"APP_AUTH_PASSWORD={password}" not in data):
        raise RuntimeError("Refusing to clean up an unidentified Compose project")
    subprocess.run(
        ["docker", "compose", "--env-file", ".env", "-f", "docker-compose.yml",
         "-p", projects[0], "down", "--volumes"],
        cwd=root, env=env, check=True, timeout=60, capture_output=True,
    )


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Run on a disposable GitHub Actions runner only")
    port, password = free_port(), secrets.token_hex(24)
    answers = [
        ("Локальный порт панели [8000]: ", str(port)),
        ("HTTPS-прокси с доменом (да/нет) [нет]: ", ""),
        ("Логин панели [admin]: ", "smoke"),
        ("Новый пароль панели (от 16 символов ASCII): ", password),
        ("Повтори пароль: ", password),
        ("по коду TOTP (да/нет) [нет]: ", ""),
        ("по IMAP с TLS (да/нет) [нет]: ", ""),
        ("у его провайдера (да/нет) [нет]: ", ""),
    ]
    with tempfile.TemporaryDirectory(prefix="mail-install-") as temp:
        root = Path(temp) / "new checkout"
        root.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": temp, "LANG": "C.UTF-8", "TERM": "xterm"}
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT, stdout=archive,
                           check=True, timeout=30)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as source:
                source.extractall(root, filter="data")
        config = root / ".env"
        if os.path.lexists(config):
            raise RuntimeError("Expected a fresh checkout without a configuration")
        try:
            status = install(root, env, [*answers, ("[0]: ", "0")], password, timeout=90)
            if status != 2 or os.path.lexists(config):
                raise RuntimeError(f"Expected clean cancellation, got status {status}")
            print("Cancellation left the checkout clean", flush=True)
            status = install(root, env, [*answers, ("[0]: ", "1")], password, timeout=300)
            if status != 0:
                raise RuntimeError(f"First installation failed ({status})")
            original = config.read_bytes()
            url = f"http://127.0.0.1:{port}"
            wait_until_ready(url, password)
            if install(root, env, [], password, timeout=20) == 0 or config.read_bytes() != original:
                raise RuntimeError("The installer did not protect the first installation")
            wait_until_ready(url, password)
            print("Fresh installation, login and repeat-run protection passed")
            from smoke_update_install import exercise_update
            exercise_update(root, url, password)
        finally:
            cleanup(root, env, password)


if __name__ == "__main__":
    main()
