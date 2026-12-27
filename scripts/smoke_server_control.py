"""Install Community with the graphical manager's backend in an isolated CI checkout."""
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]


def request(port, path, data, cookie=""):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Origin": f"http://127.0.0.1:{port}", "Cookie": cookie}
    if path == "/login":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(data).encode()
    else:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    try:
        client.request("POST", path, body=body, headers=headers)
        response = client.getresponse()
        assert response.status == (303 if path == "/login" else 200), (path, response.status)
        if path != "/login":
            assert json.loads(response.read())["ok"]
        return response.getheader("Set-Cookie", "").partition(";")[0]
    finally:
        client.close()


def exercise(root):
    # Import from the temporary export, just as a user would launch the manager
    # from a freshly unpacked ZIP. Never point it at a populated checkout.
    sys.path.insert(0, str(root / "scripts"))
    import server_control

    assert server_control.ROOT == root
    control = server_control.Control(root)
    assert control.status()["state"] == "fresh"
    with socket.socket() as test:
        test.bind(("127.0.0.1", 0))
        port = test.getsockname()[1]
        assert control.perform("install", port)["error"]
        assert not (root / ".env").exists()
    first = control.perform("install", port)
    assert first["state"] == "running" and first["setup"] and "code" not in first, first["message"]
    original = (root / ".env").read_bytes()
    docker = control.validated_docker()
    initial = (docker.container("app"), docker.container("db"))
    assert control.perform("install", port)["error"]
    owner = dict(name="Test", email="owner@example.test", password=secrets.token_urlsafe(24), two=False)
    code = control.perform("code")["code"]
    cookie = request(port, "/api/setup/unlock", {"code": code})
    assert cookie.startswith("__Host-community_setup=")
    request(port, "/api/setup/finish", {"owner": owner}, cookie)
    assert control.perform("code")["error"] and "code" not in control.status()["actions"]
    for action, expected in (("stop", "stopped"), ("start", "running"), ("restart", "running")):
        result = control.perform(action)
        assert result["state"] == expected and not result.get("error"), (action, result["message"])
        assert (root / ".env").read_bytes() == original
        if expected == "running":
            assert not result["setup"] and first["version"] == result["version"]
            assert initial == (docker.container("app"), docker.container("db"))
            assert request(port, "/login", dict(username=owner["email"], password=owner["password"], next="/"))
    print("Server control fresh installation, owner, stop, start and restart OK", flush=True)


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Run on a disposable GitHub Actions runner only")
    if not __debug__:
        raise SystemExit("Assertions required")
    with tempfile.TemporaryDirectory(prefix="community-control-") as temp:
        root = Path(temp).resolve() / "new checkout"
        root.mkdir()
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=ROOT, stdout=archive,
                           check=True, timeout=30)
            archive.seek(0)
            with tarfile.open(fileobj=archive) as source:
                source.extractall(root, filter="data")
        assert not os.path.lexists(root / ".env") and not os.path.lexists(root / ".community-updater")
        # Match the clean machine environment of the existing installer test.
        path = os.environ["PATH"]
        os.environ.clear()
        os.environ.update(PATH=path, HOME=temp, LANG="C.UTF-8")
        try:
            exercise(root)
        finally:
            config = root / ".env"
            if config.is_file() and not config.is_symlink():
                lines = config.read_text("utf8").splitlines()
                project, = [v.partition("=")[2] for v in lines if v.startswith("COMPOSE_PROJECT_NAME=")]
                assert re.fullmatch("mail-[a-f0-9]{16}", project)
                assert any(re.fullmatch("APP_SETUP_KEY=[a-f0-9]{64}", v) for v in lines)
                subprocess.run(["docker", "compose", "--env-file", ".env", "-f", "docker-compose.yml",
                                "-p", project, "down", "--volumes"], timeout=90, cwd=root,
                               check=True, capture_output=True)


if __name__ == "__main__":
    main()
