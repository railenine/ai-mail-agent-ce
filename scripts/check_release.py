"""Inspect tracked Community files, including fixtures, without printing matches."""
import io
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from verify_update import check, safe_path

MAIL = re.compile(r"(?<![\w-])[\w.+-]+@([a-z0-9][a-z0-9.-]*\.[a-z]{2,})\b", re.I)


def inspect_files(files):
    current = check(files)
    for name, raw in files.items():
        text = name + "\n" + raw.decode("utf8")
        if ("\0" in text or name.startswith(("mail-storage/", "src/dot_reader/", "src/ai/",
                                             "mcp_", "deploy/dot-archive/", "docs/ai-context/"))
                or re.search(r"(?im)^(Received: from |Return-Path: <|DKIM-Signature: v=|Delivered-To: )", text)):
            raise ValueError("Unexpected content")
        for domain in MAIL.findall(text):
            d = domain.lower()
            if not (d.endswith((".test", ".example", ".invalid", ".localhost"))
                    or d in {"example.com", "example.org", "example.net", "domain.com"}
                    or d.endswith((".example.com", ".example.org", ".example.net"))):
                raise ValueError("Non-example email address")
    return current


def scan(files, scanner):
    current = inspect_files(files)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        snapshot = base / "snapshot"
        for name, raw in files.items():
            dest = snapshot / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as f:
                f.write(raw)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS_")}
        result = subprocess.run([str(scanner.resolve()), "dir", "--redact=100", "--no-banner",
                                 "--ignore-gitleaks-allow", "--max-decode-depth=2", str(snapshot)],
                                env=env, cwd=base, timeout=180, capture_output=True)
        if result.returncode:
            raise ValueError("Gitleaks rejected the snapshot or could not complete")
    return current


def bundle(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name in sorted(files):
            item = zipfile.ZipInfo(name)
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            archive.writestr(item, files[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return out.getvalue()


def tracked():
    files = {}
    paths = subprocess.check_output(["git", "ls-files", "-s", "-z"]).split(b"\0")
    for record in filter(None, paths):
        header, path = record.split(b"\t", 1)
        name = path.decode()
        mode, oid, stage = header.split()
        if mode != b"100644" or stage != b"0" or not safe_path(name):
            raise ValueError("Unsupported Git entry")
        files[name] = oid
    result = subprocess.check_output(["git", "cat-file", "--batch"], input=b"\n".join(files.values()) + b"\n")
    stream = io.BytesIO(result)
    for name, expected in files.items():
        oid, kind, size = stream.readline().split()
        if (oid, kind) != (expected, b"blob"):
            raise ValueError("Invalid Git object")
        files[name] = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError("Truncated input")
    return files


if __name__ == "__main__":
    try:
        snapshot = tracked()
        print("Checked", scan(snapshot, Path(sys.argv[1])), len(snapshot), "files")
    except Exception:
        sys.exit("Release check failed. Review the snapshot privately.")
