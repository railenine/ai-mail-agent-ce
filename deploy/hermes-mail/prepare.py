"""Provision the dedicated gateway profile and app credentials on the mail VPS."""
import argparse
import os
from pathlib import Path
import re
import secrets
import tempfile


def atomic_write(path, data, mode, owner):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            os.fchmod(tmp.fileno(), mode)
            os.fchown(tmp.fileno(), *owner)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def learning_environment(env, *, fresh_profile, enable):
    flag = b"HERMES_BACKGROUND_LEARNING_ENABLED"
    assignment = rb"(?m)^[ \t]*(?:export[ \t]+)?" + flag + rb"[ \t]*=[^\r\n]*"
    if re.search(assignment, env):
        return re.sub(assignment, flag + b"=true", env) if enable else env
    if fresh_profile or enable:
        value = b"true" if enable else b"false"
        return env.rstrip(b"\n") + b"\n" + flag + b"=" + value + b"\n"
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-env", required=True, type=Path)
    parser.add_argument("--service-dir", default=Path("/etc/ai-mail-hermes"), type=Path)
    parser.add_argument("--enable-background-learning", action="store_true",
                        help="Enable provider analysis for an existing mailbox after owner consent")
    args = parser.parse_args()
    app = args.app_env.resolve(strict=True)
    env = app.read_bytes()
    info = app.stat()
    base = args.service_dir
    base.mkdir(mode=0o700, exist_ok=True)
    if base.is_symlink() or base.stat().st_uid or base.stat().st_mode & 0o077:
        raise SystemExit("Service directory must be private and root-owned")
    profile = base / "profile"
    profile.mkdir(mode=0o700, exist_ok=True)
    if profile.is_symlink():
        raise SystemExit("Unexpected profile directory symlink")
    os.chown(profile, 10000, 10000, follow_symlinks=False)
    provider_home = profile / "provider-home"
    provider_home.mkdir(mode=0o700, exist_ok=True)
    if provider_home.is_symlink():
        raise SystemExit("Unexpected provider home symlink")
    os.chown(provider_home, 10000, 10000, follow_symlinks=False)
    config = profile / "config.yaml"
    fresh_profile = not config.exists()
    if fresh_profile:
        atomic_write(config, Path(__file__).with_name("profile.yaml").read_bytes(), 0o600, (10000, 10000))
    key_file = base / "api.env"
    if not key_file.exists():
        key = secrets.token_hex(32)
        atomic_write(key_file, f"API_SERVER_KEY={key}\n".encode(), 0o600, (0, 0))
    match = re.fullmatch(rb"API_SERVER_KEY=([0-9a-f]{64})\n?", key_file.read_bytes())
    if not match:
        raise SystemExit("Unexpected gateway credential format")
    for name, value in ((b"HERMES_API_KEY", match[1]), (b"HERMES_API_URL", b"http://hermes-mail:8642")):
        existing = re.findall(rb"^" + name + rb"=(.*?)\r?$", env, re.MULTILINE)
        if existing and existing != [value]:
            raise SystemExit(f"Conflicting {name.decode()} in panel environment")
        if not existing:
            env = env.rstrip(b"\n") + b"\n" + name + b"=" + value + b"\n"
    env = learning_environment(env, fresh_profile=fresh_profile, enable=args.enable_background_learning)
    if env != app.read_bytes():
        atomic_write(app, env, info.st_mode & 0o777, (info.st_uid, info.st_gid))
    print("Private Hermes gateway profile and panel credentials are ready.")


if __name__ == "__main__":
    main()
