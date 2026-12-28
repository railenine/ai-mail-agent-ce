"""Create an installation-specific loopback HTTPS identity, outside the release."""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile


def private_directory(path: Path):
    # Never reset ACLs or replace an identity in an existing directory.
    path.mkdir(mode=0o700, exist_ok=False)
    if os.name == "nt":
        system = Path(os.environ["SystemRoot"]) / "System32"
        user = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"])
        sid = next(csv.reader(user.decode("ascii", "replace").splitlines()))[-1]
        if not re.fullmatch(r"S-1-(?:\d+-)+\d+", sid):
            raise ValueError("Cannot determine the current Windows user")
        subprocess.run([system / "icacls.exe", path, "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F"],
                       check=True, stdout=subprocess.DEVNULL)


def create_profile(directory: Path, port: int, openssl: str = "openssl") -> Path:
    directory = directory.resolve()
    if not 1024 <= port <= 65535 or directory.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Use a new private directory outside the installation and a port from 1024 to 65535")
    private_directory(directory)
    tls = directory / "tls"
    tls.mkdir(mode=0o700)
    key, cert = tls / "server.key", tls / "server.pem"
    ca = directory / "root.pem"

    def run(*args):
        subprocess.run([openssl, *args], check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)

    with tempfile.TemporaryDirectory(dir=directory) as work:
        issuer = Path(work) / "issuer.key"
        csr = Path(work) / "server.csr"
        extensions = Path(work) / "extensions.cnf"
        extensions.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                              "extendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n", encoding="ascii")
        common = ("-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-sha256")
        run("req", *common, "-x509", "-keyout", issuer, "-out", ca, "-days", "400",
            "-subj", "/CN=Community local " + secrets.token_hex(8),
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        run("req", *common, "-keyout", key, "-out", csr, "-subj", "/CN=127.0.0.1")
        run("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", issuer, "-set_serial",
            "0x" + secrets.token_hex(16), "-out", cert, "-days", "365", "-sha256", "-extfile", extensions)
        run("verify", "-purpose", "sslserver", "-verify_ip", "127.0.0.1", "-CAfile", ca, cert)
    if os.name != "nt":
        key.chmod(0o600)
    profile = directory / "aima.local.json"
    profile.write_text(json.dumps({"format": "community.local.v1", "origin": f"https://127.0.0.1:{port}",
                                   "ca_pem": ca.read_text(encoding="ascii")}), encoding="utf-8")
    # JSON is a YAML subset. Only mount the server identity, read-only.
    override = {"services": {"app": {
        "ports": [f"127.0.0.1:{port}:18443"],
        "volumes": [{"type": "bind", "source": tls.as_posix().replace("$", "$$"),
                     "target": "/run/community-local", "read_only": True}],
        "environment": {"APP_AIMA_TLS_DIR": "/run/community-local", "APP_AIMA_TLS_CONTAINER": "true",
                        "APP_AIMA_TLS_PORT": "18443"},
    }}}
    (directory / "compose.aima.yaml").write_text(json.dumps(override, indent=2), encoding="utf-8")
    return profile


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--port", type=int, default=18443)
    parser.add_argument("--openssl", default="openssl")
    args = parser.parse_args()
    try:
        print(create_profile(args.directory, args.port, args.openssl))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Could not create the local profile ({type(error).__name__}). Check permissions and OpenSSL.\n")
