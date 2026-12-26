"""End-to-end update on the disposable project created by smoke_docker_install."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch
import zipfile

import community_updater as host
from smoke_compose import request


def signed_fixture(root, dest, current, target):
    # Use the tracked public layout only, never the temporary installation's .env.
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=host.ROOT).decode().split("\0")[:-1]
    archive = dest / f"ai-mail-agent-community-{target}.zip"
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as out:
        for name in files:
            assert host.trusted.safe_path(name)
            content = (root / name).read_bytes().replace(b"\r\n", b"\n")
            if name == "src/__init__.py":
                content = content.replace(f'"{current}"'.encode(), f'"{target}"'.encode())
            if name == "CHANGELOG.md":
                content = f"## {target}\n\nDisposable update.\n\n".encode() + content
            out.writestr(name, content)
    manifest = dest / "SHA256SUMS"
    manifest.write_bytes((sha256(archive.read_bytes()).hexdigest() + "  " + archive.name + "\n").encode("ascii"))
    key = dest / "disposable"
    exe = str(host.trusted.ssh_keygen())
    subprocess.run([exe, "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", str(key)], check=True)
    subprocess.run([exe, "-Y", "sign", "-f", str(key), "-n", host.trusted.NAMESPACE, str(manifest)],
                   check=True, capture_output=True)
    public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
    return archive, public


def enqueue(agent, action, version):
    # Only replace release discovery. Exercise the real panel queue and the host bridge.
    probe = """
from src.api import community_updates as api
import sys
action, target = sys.argv[1:]
if action == 'install':
    data = api._prefs()
    data.update(available=dict(version=target, notes='fixture', published_at='2026-01-01T00:00:00Z'),
                checked_at=api.datetime.now(api.UTC).isoformat())
    api._write('preferences',data)
job = api._queue(api.Confirmation(confirm=True, version=target),action)['job']
assert job['phase']=='queued'
"""
    agent.docker.run("exec", agent.cid, "python", "-c", probe, action, version)
    agent.tick()


def exercise_update(root, url, password):
    assert root != host.ROOT and not (root / ".git").exists()
    assert f"APP_AUTH_PASSWORD={password}" in (root / ".env").read_text().splitlines()
    docker = host.Docker(root)
    agent = host.Supervisor(docker, host.private(root / ".community-updater"))
    agent.connect()
    original = request(url, password, "/health")
    assert original["version"] == agent.current and not original["monitor_running"]
    current = agent.current
    major, minor, patch_number, *_ = host.trusted.release_order(current)
    target = f"{major}.{minor}.{patch_number + 1}"
    with tempfile.TemporaryDirectory() as temp:
        archive, key = signed_fixture(root, Path(temp), current, target)
        with (patch.object(host.catalog, "discover", return_value={"version": target}),
              patch.object(host.catalog, "download", return_value=archive),
              patch.object(host.trusted, "PUBLIC_KEY", key)):
            enqueue(agent, "install", target)
            assert agent.data["job"]["phase"] == "completed", agent.data["job"]["message"]
            assert request(url, password, "/health")["version"] == target
            enqueue(agent, "rollback", current)
            assert agent.data["job"]["phase"] == "completed" and agent.current == current
            assert request(url, password, "/health")["version"] == current
            # Fault injection after a real switch. Recovery must bring the old image up.
            check = docker.check
            def reject_new(version, image):
                if version == target:
                    raise host.Stop("Synthetic health failure")
                return check(version, image)
            with patch.object(docker, "check", side_effect=reject_new):
                enqueue(agent, "install", target)
            assert agent.data["job"]["phase"] == "recovered"
            assert request(url, password, "/health")["version"] == current
    backups = list((agent.folder / "backups").iterdir())
    assert len(backups) == 3
    for backup in backups:
        expected = json.loads((backup / "checksums.json").read_bytes())
        assert set(expected) == {".env", "database.dump", "archive.tar"}
        assert all(sha256((backup / name).read_bytes()).hexdigest() == digest for name, digest in expected.items())
    print("Signed update, manual rollback, failed start recovery and backups OK", flush=True)
