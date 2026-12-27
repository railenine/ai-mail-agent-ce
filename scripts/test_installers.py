"""Test both host launchers with a fake Docker CLI, without a daemon or user configuration."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
HEADER = "# Created by scripts/setup_env.py. Private file. Do not commit or share."
PROJECT = "mail-0123456789abcdef"

SH_DOCKER = """#!/bin/sh
echo "$*" >> calls
case "$1 $2" in
    "context inspect") echo unix:///var/run/docker.sock ;;
    "run --rm")
        [ "$CASE" = cancel ] && exit 2
        cp fixture .env ;;
    "compose --env-file") [ "$CASE" = up_error ] && exit 1 ;;
esac
exit 0
"""

PS_DRIVER = r"""
$ErrorActionPreference = 'Stop'
function docker {
    $global:LASTEXITCODE = 0
    Add-Content -LiteralPath calls -Encoding ascii -Value ($args -join ' ')
    switch ("$($args[0]) $($args[1])") {
        'context inspect' { 'npipe:////./pipe/dockerDesktopLinuxEngine' }
        'run --rm' {
            if ($env:CASE -eq 'cancel') { $global:LASTEXITCODE = 2 }
            else { Copy-Item -LiteralPath fixture -Destination .env }
        }
        'compose --env-file' {
            if ($env:CASE -eq 'up_error') { $global:LASTEXITCODE = 1 }
        }
    }
}
& './new checkout/install.ps1' -Web:($env:CASE -eq 'web')
exit $LASTEXITCODE
"""


@pytest.mark.parametrize("kind", ["sh", "pwsh"])
@pytest.mark.parametrize("case", ["fresh", "web", "cancel", "existing", "override", "duplicate", "up_error"])
def test_launcher(kind, case, tmp_path):
    root = tmp_path / "new checkout"
    root.mkdir()
    (root / "scripts").mkdir()
    (root / "scripts/setup_env.py").touch()
    (root / "docker-compose.yml").touch()
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "PROGRAMFILES", "APPDATA",
        "LOCALAPPDATA", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR",
    }}
    env["CASE"] = case
    if kind == "sh":
        shutil.copyfile(ROOT / "install.sh", root / "install.sh")
        stub = tmp_path / "docker"
        stub.write_text(SH_DOCKER, encoding="utf-8", newline="\n")
        stub.chmod(0o700)
        if os.name == "nt":
            # Use Git Bash instead of the WSL forwarding executable.
            bash = Path(os.environ["ProgramFiles"]) / "Git/bin/bash.exe"
            command = [str(bash), "--noprofile", "--norc", "-c",
                       'export PATH="$PWD:$PATH"; exec sh "new checkout/install.sh"']
        else:
            env["PATH"] = str(tmp_path) + os.pathsep + env["PATH"]
            command = ["sh", "new checkout/install.sh"]
        if case == "web":
            if os.name == "nt":
                command[-1] += " --web"
            else:
                command.append("--web")
    else:
        shutil.copyfile(ROOT / "install.ps1", root / "install.ps1")
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-Command", PS_DRIVER]

    if case == "existing":
        (root / ".env").write_bytes(b"untouched")
    if case == "override":
        env["APP_ENV_FILE"] = "elsewhere"
    fixture = f"{HEADER}\nCOMPOSE_PROJECT_NAME={PROJECT}\nAPP_PORT=8123\nAPP_AUTH_PASSWORD=do-not-show\n"
    if case == "duplicate":
        fixture += "APP_PORT=8124\n"
    (root / "fixture").write_text(fixture, encoding="utf-8", newline="\n")
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, timeout=30)
    output = result.stdout + result.stderr
    assert b"do-not-show" not in output
    calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
    up = [line for line in calls if line.startswith("compose --env-file")]
    if case in {"existing", "override"}:
        assert not calls and result.returncode != 0
        if case == "existing":
            assert (root / ".env").read_bytes() == b"untouched"
        return
    wizard, = [line for line in calls if line.startswith("run ")]
    assert "--network none" in wizard and "--docker-install" in wizard and "docker.sock" not in wizard
    assert ("--web" in wizard.split()) == (case == "web")
    if case in {"cancel", "duplicate"}:
        assert not up and result.returncode != 0
        if case == "cancel":
            assert result.returncode == 2 and not (root / ".env").exists()
        return
    assert up == [f"compose --env-file .env -f docker-compose.yml -p {PROJECT} up -d --build --wait"]
    assert (root / ".env").read_text() == fixture
    assert (result.returncode == 0) == (case in {"fresh", "web"})
    assert (b"http://127.0.0.1:8123/" in output) == (case in {"fresh", "web"})
