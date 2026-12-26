"""Check Community's direct imports, dependency pins and optional runtime manifest."""
import ast
from importlib.metadata import distribution
import json
from pathlib import Path
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name as canonical

ROOT = Path(__file__).resolve().parents[1]
# SQLAlchemy URLs, Settings.env_file and Uvicorn's automatically selected backends.
DYNAMIC = {"asyncpg", "aiosqlite", "python-dotenv", "httptools", "uvloop"}
IMPORT_NAMES = {"dotenv": "python-dotenv", "yaml": "pyyaml", "PIL": "pillow"}
# Tools included in the Python base image. Check them if required by the app.
BOOTSTRAP = {"pip", "wheel", "setuptools", "packaging"}


def pins(path, includes=()):
    result = {}
    pending = set(includes)
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.partition("#")[0].strip()
        if not line:
            continue
        if line in pending:
            pending.remove(line)
            continue
        req = Requirement(line)
        specs = list(req.specifier)
        if (req.extras or len(specs) != 1 or specs[0].operator != "=="
                or "*" in specs[0].version or req.url):
            raise ValueError(f"{path.name}: pin a single version without extras: {line}")
        if req.marker and not req.marker.evaluate():
            continue
        key = canonical(req.name)
        if key in result:
            raise ValueError(f"{path.name}: duplicate {key}")
        result[key] = specs[0].version
    if pending:
        raise ValueError(f"{path.name}: missing {sorted(pending)}")
    return result


def imports(*folders):
    modules = set()
    for folder in folders:
        for path in (ROOT / folder).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
                if isinstance(node, ast.Import):
                    modules.update(a.name.split(".")[0] for a in node.names)
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules.add(node.module.split(".")[0])
    return {canonical(IMPORT_NAMES.get(m, m)) for m in modules - sys.stdlib_module_names}


def closure(direct, locked):
    """Walk only active dependencies of the selected packages."""
    todo = list(direct)
    seen = set()
    while todo:
        key = todo.pop()
        if key in seen:
            continue
        if key not in locked:
            raise ValueError(f"Unpinned dependency: {key}")
        pkg = distribution(key)
        if pkg.version != locked[key]:
            raise ValueError(f"{key}: installed {pkg.version}, expected {locked[key]}")
        seen.add(key)
        for raw in pkg.requires or ():
            req = Requirement(raw)
            if not req.marker or req.marker.evaluate({"extra": ""}):
                if req.extras:
                    raise ValueError(f"Review transitive extras: {raw}")
                todo.append(canonical(req.name))
    return seen


def check_direct(direct, used):
    unused = direct.keys() - used
    if unused:
        raise ValueError(f"Unused direct dependencies: {sorted(unused)}")


def check_image(manifest, expected):
    actual = {canonical(item["name"]): item["version"] for item in manifest}
    extra = actual.keys() - expected.keys() - BOOTSTRAP
    changed = {k for k, version in expected.items() if actual.get(k) != version}
    if extra or changed:
        raise ValueError(f"Unexpected image packages: {sorted(extra)}, missing or changed: {sorted(changed)}")


def main():
    panel = pins(ROOT / "requirements.txt", ["-c constraints.txt"])
    tests = pins(ROOT / "requirements-test.txt", ["-r requirements.txt", "-c constraints-test.txt"])
    indirect = pins(ROOT / "constraints.txt")
    dev = pins(ROOT / "constraints-test.txt")
    locked = panel | tests | indirect | dev
    if len(locked) != sum(map(len, (panel, tests, indirect, dev))):
        raise ValueError("A dependency is pinned in multiple files")
    source = imports("src", "alembic") - {"src"}
    check_direct(panel, source | DYNAMIC)
    check_direct(tests, imports("tests", "scripts"))
    missing = source - panel.keys()
    if missing:
        raise ValueError(f"Undeclared runtime imports: {sorted(missing)}")
    runtime = closure(panel, panel | indirect)
    all_packages = closure(panel | tests, locked)
    stale = (indirect.keys() - runtime) | (dev.keys() - all_packages)
    if stale:
        raise ValueError(f"Unused constraints: {sorted(stale)}")
    if len(sys.argv) > 1:
        image = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        check_image(image, {k: locked[k] for k in runtime})
    print(f"Panel: {len(runtime)} packages. Test environment: {len(all_packages)} packages.")


if __name__ == "__main__":
    main()
