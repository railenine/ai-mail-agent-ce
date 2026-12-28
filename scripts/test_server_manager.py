"""Exercise the real loopback server and state machine without the machine's Docker context."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import threading
import time
from unittest.mock import Mock

import pytest

import server_manager as app
from server_control import report


def fresh():
    return report("fresh", "Install", "install")


def running(setup=False):
    return report("running", "OK", "restart", "stop", *(["code"] if setup else []),
                  port=8011, version="0.12.0", setup=setup)


def wait(manager):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        with manager.lock:
            if not manager.busy:
                break
        time.sleep(.005)
    else:
        pytest.fail("Background operation stalled")
    return manager.request("status")


@pytest.fixture
def manager(tmp_path):
    item = app.Manager(tmp_path)
    item.picker = True
    item.control = Mock(root=tmp_path)
    item.control.status.return_value = fresh()
    return item


@pytest.fixture
def api(manager):
    with app.Server(manager) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01))
        thread.start()
        try:
            def call(path="/api", *, method="POST", body=None, **headers):
                with closing(HTTPConnection(server.host, timeout=5)) as conn:
                    data = {"action": "status"} if body is None else body
                    data = data if isinstance(data, bytes) else json.dumps(data).encode()
                    defaults = {"Origin": "http://" + server.host, "X-Manager-Token": server.token,
                                "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}
                    conn.request(method, path, body=data if method == "POST" else None, headers={**defaults, **headers})
                    result = conn.getresponse()
                    return result.status, result.headers, result.read()
            yield server, call
        finally:
            server.shutdown()
            thread.join(3)


def test_manager_does_not_expose_files_or_bearer(api):
    server, call = api
    assert server.server_address[0] == "127.0.0.1"
    for path in app.ASSETS:
        status, headers, body = call(path, method="GET")
        assert status == 200 and body and server.token.encode() not in body
        assert headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["Access-Control-Allow-Origin"] is None
    for path in ["/.env", "/../.env", "/static/", "/api", "/manager.js?x", "/scripts/setup_env.py"]:
        assert call(path, method="GET")[0] == 404
    assert call("/", method="GET", Host="example.test")[0] == 403
    assert call()[0] == 200


@pytest.mark.parametrize("headers", [
    {"X-Manager-Token": ""}, {"Origin": "null"}, {"Origin": "https://example.test"},
    {"Host": "localhost"}, {"Sec-Fetch-Site": "cross-site"}, {"Content-Type": "text/plain"},
    {"Transfer-Encoding": "identity"},
])
def test_bad_request_never_starts_work(api, manager, headers):
    assert api[1](**headers)[0] in (400, 403)
    manager.control.status.assert_not_called()


@pytest.mark.parametrize("body", [
    b"0", b"{", b"x" * 513, dict(action="install"), dict(action="install", port=1023),
    dict(action="install", port=True), dict(action="install", port=65536), dict(action="install", port="8011"),
    dict(action="choose", root="other"), dict(action="stop", port=None), dict(action="start", command="other"),
])
def test_invalid_arguments_rejected(api, manager, body):
    assert api[1](body=body)[0] == 400
    manager.control.perform.assert_not_called()


@pytest.mark.parametrize("port", [6000, 6667, 10080])
def test_browser_restricted_port_does_not_create_settings(manager, port):
    manager.request("status")
    wait(manager)
    manager.request("install", port)
    result = wait(manager)
    assert result["error"] and "install" in result["actions"]
    manager.control.perform.assert_not_called()


def test_single_install_and_ephemeral_code(api, manager):
    _, call = api
    assert call()[0] == 200
    assert wait(manager)["state"] == "fresh"
    gate = threading.Event()

    def install(action, port):
        assert (action, port) == ("install", 8011)
        assert gate.wait(5)
        return running(True)

    manager.control.perform.side_effect = install
    try:
        for action in ("install", "install", "close", "status"):
            status, _, body = call(body={"action": action, **({"port": 8011} if action == "install" else {})})
            assert status == 200 and json.loads(body)["busy"] == "install"
    finally:
        gate.set()
    assert wait(manager)["setup"]
    manager.control.perform.assert_called_once_with("install", 8011)
    manager.control.perform.side_effect = None
    manager.control.perform.return_value = dict(running(True), code="one-time")
    assert json.loads(call(body=dict(action="code"))[2])["code"] == "one-time"
    assert "code" not in json.loads(call()[2])
    assert manager.request("close")["closed"] and manager.expired()
    assert manager.request("stop")["closed"]
    assert manager.control.perform.call_count == 2


def test_bad_signature_stays_blocked_and_valid_signature_rechecked(manager, monkeypatch):
    manager.request("status")
    wait(manager)
    monkeypatch.setattr(app, "pick", lambda _: Path("release.zip"))
    verify = Mock(side_effect=ValueError("private diagnostic"))
    monkeypatch.setattr(app, "verify_copy", verify)
    manager.request("verify")
    result = wait(manager)
    assert "private diagnostic" not in str(result) and "install" not in result["actions"]
    assert manager.request("install", 8011)["error"]
    verify.side_effect = None
    manager.request("verify")
    assert wait(manager)["verified"]
    verify.side_effect = ValueError()
    manager.request("install", 8011)
    assert not wait(manager)["verified"]
    assert verify.call_count == 3
    manager.control.perform.assert_not_called()


def test_zip_comparison_includes_launcher(manager, monkeypatch, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/__init__.py").write_bytes(b'__version__ = "0.12.0"\n')
    monkeypatch.setattr(app, "ROOT", tmp_path)
    (tmp_path / "Community.pyw").write_bytes(b"exact")
    verify = Mock(return_value={"Community.pyw": b"exact"})
    monkeypatch.setattr(app.updater.trusted, "verify_signed", verify)
    app.verify_copy("zip")
    verify.assert_called_once_with("zip", "0.12.0")
    (tmp_path / "Community.pyw").write_bytes(b"different")
    with pytest.raises(ValueError):
        app.verify_copy("zip")


def test_choose_native_folder_only(manager, tmp_path, monkeypatch):
    manager.request("status")
    wait(manager)
    folder = tmp_path / "existing"
    folder.mkdir()
    (folder / ".env").touch()
    selected = Mock(root=folder)
    selected.status.return_value = running()
    monkeypatch.setattr(app, "pick", lambda _: folder)
    monkeypatch.setattr(app, "Control", lambda path: selected if path == folder else None)
    manager.request("choose")
    result = wait(manager)
    assert result["folder"] == "existing" and result["state"] == "running"
    assert "install" not in result["actions"] and "updates_on" in result["actions"]
    assert manager.request("install", 8000)["error"]
    selected.perform.assert_not_called()


def test_updater_has_exclusive_ownership_and_stops_cleanly(manager, monkeypatch):
    manager.control.status.return_value = running()
    service = Mock()
    monkeypatch.setattr(app.updater, "Supervisor", Mock(return_value=service))
    manager.request("status")
    wait(manager)
    try:
        manager.request("updates_on")
        on = wait(manager)
        assert on["updates"] and on["actions"] == ["updates_off"]
        service.connect.assert_called_once()
        assert manager.request("restart")["error"]
        manager.control.perform.assert_not_called()
    finally:
        if manager.updates:
            manager.request("updates_off")
            assert not wait(manager)["updates"]
    manager.control.validated_docker.side_effect = RuntimeError("private config")
    manager.request("updates_on")
    failed = wait(manager)
    assert failed["error"] and not failed["updates"] and "private config" not in str(failed)


def test_timeout_and_only_known_schema_transition(manager):
    manager.seen -= 601
    assert manager.expired()
    plan = app.updater.update_plan
    assert plan.migration("0.11.0", "0.12.0") is None
    assert plan.migration("0.10.0", "0.12.0")["to_revision"] == plan.NEW
    assert plan.migration("0.12.0", "0.9.0")["direction"] == "downgrade"
    assert plan.expected("0.16.0") is None
    assert plan.expected("0.15.0") == plan.SYNC
    assert plan.migration("0.14.0", "0.15.0") is None
    assert plan.expected("0.14.0") == plan.SYNC
    assert plan.expected("0.14.1-rc.1") == plan.SYNC
    assert plan.skips_revision("0.10.0", "0.14.0")
    assert plan.migration("0.10.0", "0.14.0") is None
    assert plan.migration("0.13.0", "0.14.0")["direction"] == "upgrade"
    assert plan.migration("0.14.0", "0.13.0")["direction"] == "downgrade"
    assert plan.expected("0.13.0") == plan.NEW
    assert plan.migration("0.12.0", "0.13.0") is None
    assert plan.migration("0.13.0", "0.12.0") is None
    assert plan.expected("0.12.0") == plan.NEW
