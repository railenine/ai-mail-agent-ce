"""Check a signed Community release offline with a previously trusted verifier."""
import argparse
import base64
import hashlib
import io
import os
import re
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath

LIMIT = 64 * 1024 * 1024
NAMESPACE = "ai-mail-agent-community-release-v1"
IDENTITY = "community-release"
# Trust only the owner key installed with this verified copy of the utility.
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBuUJg4tQ10PK0FTiiBOlZeX7+4QTsRPW9aJOQ66+Ruz"
VERSION = r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}(?:-rc\.[1-9]\d*)?"
REQUIRED = {"src/__init__.py", "src/main.py", "docker-compose.yml", "LICENSE",
            "CHANGELOG.md", ".env.example", "install.sh", "install.ps1", "alembic.ini"}


def safe_path(name):
    parts = name.split("/")
    return (re.fullmatch(r"[a-zA-Z0-9._/-]+", name)
            and all(part not in ("", ".", "..") and not part.endswith(".")
                    and not PureWindowsPath(part).is_reserved()
                    and (not part.startswith(".") or part in (
                        ".github", ".dockerignore", ".gitattributes", ".gitignore", ".env.example"))
                    for part in parts)
            and not name.lower().endswith((".eml", ".mbox", ".db", ".sqlite", ".key", ".pem", ".pfx",
                                            ".zip", ".log", ".bak", ".pyc", ".dump", ".env")))


def version(content):
    found = re.findall(r'^__version__ = "(' + VERSION + ')"$', content.decode("utf8"), re.M)
    if len(found) != 1:
        raise ValueError("Invalid version")
    return found[0]


def check(files):
    if not REQUIRED.issubset(files) or len({n.lower() for n in files}) != len(files):
        raise ValueError("Incomplete or ambiguous layout")
    if not all(safe_path(n) for n in files):
        raise ValueError("Unexpected path")
    current = version(files["src/__init__.py"])
    if not re.search(r"^## " + re.escape(current) + r"$", files["CHANGELOG.md"].decode(), re.M):
        raise ValueError("Missing release notes")
    return current


def verify(path, expected, target):
    """Content and structure only, for use by the packager after establishing trust."""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", expected) or not re.fullmatch(VERSION, target):
        raise ValueError("Invalid SHA-256 or version")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != expected.lower():
        raise ValueError("Size or SHA-256 mismatch")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        entries = z.infolist()
        if len(entries) > 5000 or sum(i.file_size for i in entries) > LIMIT or z.comment:
            raise ValueError("Unsupported archive")
        files = {}
        for item in entries:
            name = item.orig_filename
            if (not safe_path(name) or name in files or name != item.filename
                    or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError("Unexpected archive entry")
            files[name] = z.read(item)
    if check(files) != target:
        raise ValueError("Unexpected version")
    return files


def ssh_keygen():
    if os.name == "nt":
        paths = [Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh-keygen.exe"]
    else:
        paths = [Path(p) / "ssh-keygen" for p in ("/usr/bin", "/usr/local/bin", "/opt/homebrew/bin")]
    for path in paths:
        if path.is_file():
            return path
    raise OSError("Install OpenSSH with ssh-keygen -Y support")


def fingerprint():
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", PUBLIC_KEY):
        raise ValueError("Missing or invalid trusted key")
    blob = base64.b64decode(PUBLIC_KEY.split()[1], validate=True)
    if not blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20") or len(blob) != 51:
        raise ValueError("Invalid trusted key")
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def signed_digest(manifest, signature, target):
    """Authenticate one exact product, version and file name. No key from the download."""
    fingerprint()
    if not re.fullmatch(VERSION, target, re.ASCII) or len(target) > 64:
        raise ValueError("Invalid target version")
    name = f"ai-mail-agent-community-{target}.zip"
    if (len(manifest) != 67 + len(name) or not re.fullmatch(b"[a-f0-9]{64}", manifest[:64])
            or manifest[64:] != f"  {name}\n".encode("ascii")):
        raise ValueError("Expected one exact SHA256SUMS record for this version")
    if not 1 <= len(signature) <= 8192:
        raise ValueError("Invalid signature size")
    with tempfile.TemporaryDirectory() as tmp:
        allowed = Path(tmp) / "allowed"
        detached = Path(tmp) / "signature"
        allowed.write_bytes(f"{IDENTITY} {PUBLIC_KEY}\n".encode("ascii"))
        detached.write_bytes(signature)
        reply = subprocess.run([str(ssh_keygen()), "-Y", "verify", "-I", IDENTITY, "-n", NAMESPACE,
                                "-f", str(allowed), "-s", str(detached)],
                               cwd=tmp, input=manifest, capture_output=True, timeout=15)
        if reply.returncode != 0:
            raise ValueError("Release signature rejected")
    return manifest[:64].decode("ascii")


def release_order(target):
    if not re.fullmatch(VERSION, target, re.ASCII) or len(target) > 64:
        raise ValueError("Invalid version")
    core, _, rc = target.partition("-rc.")
    return (*map(int, core.split(".")), not rc, int(rc or "0"))


def verify_signed(path, target):
    installed = Path(__file__).resolve().parents[1] / "src" / "__init__.py"
    if installed.is_file() and release_order(target) < release_order(version(installed.read_bytes())):
        raise ValueError("Older release rejected. Use the documented backup recovery procedure.")
    if path.name != f"ai-mail-agent-community-{target}.zip":
        raise ValueError("Archive name does not match the requested release")
    with path.with_name("SHA256SUMS").open("rb") as f:
        manifest = f.read(1024)
    with path.with_name("SHA256SUMS.sig").open("rb") as f:
        signature = f.read(8193)
    expected = signed_digest(manifest, signature, target)
    return verify(path, expected, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fingerprint", action="version", version=fingerprint() if PUBLIC_KEY else "No pinned key")
    parser.add_argument("archive", type=Path)
    parser.add_argument("target", help="Exact version without the v prefix")
    parser.add_argument("--stage", type=Path, help="Write verified files to a NEW directory")
    args = parser.parse_args()
    try:
        files = verify_signed(args.archive, args.target)
        if args.stage:
            args.stage.mkdir(mode=0o700, exist_ok=False)
            for name, data in files.items():
                dest = args.stage / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as f:
                    f.write(data)
    except (ValueError, OSError, zipfile.BadZipFile, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Update stopped: {error}\n")
    print(f"Verified {args.target}, {len(files)} files, signer {fingerprint()}. No services changed.")


if __name__ == "__main__":
    main()
