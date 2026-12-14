"""Synthetic fixtures only. Do not execute code from a candidate."""
import hashlib
import subprocess
import sys
import zipfile

import pytest

import verify_update as updates
from check_release import bundle, inspect_files, scan
from verify_update import REQUIRED, main, verify

TARGET = "1.2.3-rc.4"


def fixture():
    files = dict.fromkeys(REQUIRED, b"")
    files["src/__init__.py"] = f'__version__ = "{TARGET}"\n'.encode()
    files["CHANGELOG.md"] = f"## {TARGET}\n".encode()
    return files


def write(tmp_path, files):
    path = tmp_path / f"ai-mail-agent-community-{TARGET}.zip"
    path.write_bytes(bundle(files))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def generate(tmp_path, label):
    key = tmp_path / label
    subprocess.run([str(updates.ssh_keygen()), "-q", "-t", "ed25519", "-C", "test",
                    "-N", "", "-f", str(key)], check=True)
    public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
    return key, public


@pytest.fixture
def signed(tmp_path, monkeypatch):
    path, digest = write(tmp_path, fixture())
    manifest = tmp_path / "SHA256SUMS"
    manifest.write_bytes(f"{digest}  {path.name}\n".encode())
    key, public = generate(tmp_path, "signer")
    monkeypatch.setattr(updates, "PUBLIC_KEY", public)
    subprocess.run([str(updates.ssh_keygen()), "-Y", "sign", "-n", updates.NAMESPACE,
                    "-f", str(key), str(manifest)], check=True)
    return path, manifest, tmp_path / "SHA256SUMS.sig"


def test_stage_verified_files_once(tmp_path, monkeypatch, signed):
    files = fixture()
    path, _, _ = signed
    assert path.read_bytes() == bundle(dict(reversed(list(files.items()))))
    dest = tmp_path / "next"
    args = ["verify_update.py", str(path), TARGET, "--stage", str(dest)]
    monkeypatch.setattr(sys, "argv", args)
    main()
    assert all((dest / k).read_bytes() == v for k, v in files.items())
    (dest / ".env").write_text("unchanged")
    with pytest.raises(SystemExit):
        main()
    assert (dest / ".env").read_text() == "unchanged"


@pytest.mark.parametrize("case", ["missing", "corrupt", "key", "namespace", "extra", "modified",
                                  "changed-hash", "version", "legacy", "timeout", "scanner-missing"])
def test_reject_before_staging(signed, monkeypatch, tmp_path, case):
    path, manifest, signature = signed
    dest = tmp_path / "next"
    args = ["verify_update.py", str(path), TARGET, "--stage", str(dest)]
    if case == "missing":
        signature.unlink()
    if case == "corrupt":
        signature.write_bytes(b"invalid")
    if case == "key":
        _, public = generate(tmp_path, "other")
        monkeypatch.setattr(updates, "PUBLIC_KEY", public)
    if case == "namespace":
        monkeypatch.setattr(updates, "NAMESPACE", "another-purpose")
    if case == "extra":
        manifest.write_bytes(manifest.read_bytes() * 2)
    if case in ("modified", "changed-hash"):
        path.write_bytes(path.read_bytes() + b"tampered")
        if case == "changed-hash":
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            manifest.write_bytes(f"{digest}  {path.name}\n".encode())
    if case == "version":
        args[2] = "1.2.3"
    if case == "legacy":
        args.insert(2, manifest.read_text()[:64])
    if case == "timeout":
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired("verify", 15)
        monkeypatch.setattr(subprocess, "run", timeout)
    if case == "scanner-missing":
        monkeypatch.setattr(updates, "ssh_keygen", lambda: tmp_path / "absent")
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code != 0 and not dest.exists()


def test_corrupt_and_wrong_version(tmp_path):
    path, digest = write(tmp_path, fixture())
    with pytest.raises(ValueError):
        verify(path, digest, "1.2.3")
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ValueError):
        verify(path, digest, TARGET)


def test_order_and_downgrade_block(signed, tmp_path, monkeypatch):
    releases = ["1.0.0-rc.2", "1.0.0-rc.10", "1.0.0", "1.0.1-rc.1", "1.2.0", "1.10.0"]
    assert sorted(reversed(releases), key=updates.release_order) == releases
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").write_bytes(b'__version__ = "1.2.3"\n')
    monkeypatch.setattr(updates, "__file__", str(tmp_path / "scripts" / "verify_update.py"))
    with pytest.raises(ValueError, match="Older release"):
        updates.verify_signed(signed[0], TARGET)


def test_pinned_release_identity():
    assert updates.fingerprint() == "SHA256:enVnpJYufynImB1gVpjiPs2AC/x8vb2buXbybv4xdSU"


@pytest.mark.parametrize("bad", ["../x", "/x", ".git/config", ".env", "a/.env",
                                 "test.pem", "old.eml", "SRC/MAIN.PY", "x:N", "CON.txt"])
def test_forbidden_entries(tmp_path, bad):
    with pytest.raises(ValueError):
        verify(*write(tmp_path, {**fixture(), bad: b"x"}), TARGET)


def test_backslash_in_raw_zip_entry(tmp_path):
    path, _ = write(tmp_path, {**fixture(), "bad/path": b""})
    # ZipInfo normalizes backslashes on Windows while writing the archive.
    path.write_bytes(path.read_bytes().replace(b"bad/path", b"bad\\path"))
    with pytest.raises(ValueError):
        verify(path, hashlib.sha256(path.read_bytes()).hexdigest(), TARGET)


def test_symlink(tmp_path):
    path, _ = write(tmp_path, fixture())
    with zipfile.ZipFile(path, "a") as archive:
        link = zipfile.ZipInfo("link")
        link.external_attr = 0o120777 << 16
        archive.writestr(link, "../out")
    with pytest.raises(ValueError):
        verify(path, hashlib.sha256(path.read_bytes()).hexdigest(), TARGET)


def test_private_content_and_scanner_failure(tmp_path):
    assert inspect_files(fixture()) == TARGET
    for data in [b"person" + b"@" + b"not-example.org", b"Received: from host", b"\0"]:
        with pytest.raises(ValueError):
            inspect_files({**fixture(), "file.txt": data})
    with pytest.raises(OSError):
        scan(fixture(), tmp_path / "missing")
