"""Anonymous Community release transport. Verify the signed files before use.

The host updater also loads this file with isolated Python, outside the app.
"""

import http.client
import io
import json
import re
import time
import unicodedata
from contextlib import suppress
from datetime import datetime
from pathlib import Path


_REPO = "railenine/ai-mail-agent-ce"
_CATALOG = f"/repos/{_REPO}/releases?per_page=100"
_CDN = "release-assets.githubusercontent.com"
_VERSION = r"(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}(?:-rc\.[1-9]\d*)?"
_LIMIT = 64 * 1024 * 1024
_HEADERS = {"User-Agent": "ai-mail-agent-community-updater", "Accept-Encoding": "identity"}
_IO_ERRORS = (OSError, http.client.HTTPException, ValueError, RecursionError)


class CatalogError(ValueError):
    """A message safe to display. Never forward a signed CDN URL or raw HTTP error."""


def order(version: str) -> tuple[int, int, int, bool, int]:
    """Keep the same accepted versions and order as scripts/verify_update.py."""
    if (not isinstance(version, str) or len(version) > 64
            or not re.fullmatch(_VERSION, version, re.ASCII)):
        raise CatalogError("Некорректная версия Community.")
    core, _, rc = version.partition("-rc.")
    return (*map(int, core.split(".")), not rc, int(rc or "0"))


def _assets(version):
    return {"SHA256SUMS": 1024, "SHA256SUMS.sig": 8192,
            f"ai-mail-agent-community-{version}.zip": _LIMIT}


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CatalogError("Время ожидания ответа GitHub истекло.")
    return min(10, remaining)


def _cdn_path(location):
    # Accept only GitHub's direct release-asset redirect. Never follow a URL
    # from release JSON, a relative Location, a generic proxy or another hop.
    prefix = f"https://{_CDN}"
    path = location.removeprefix(prefix)
    if (path == location or len(path) > 8192 or not re.fullmatch(
            r"/github-production-release-asset/[0-9]+/[a-fA-F0-9-]+(?:\?[!-~]+)?", path)
            or "#" in path or "\\" in path):
        raise CatalogError("GitHub вернул неподходящий адрес загрузки.")
    return path


def _copy(response, stream, limit, deadline, *, catalog):
    if (response.status != 200 or response.getheader("Content-Range") is not None
            or response.getheader("Content-Encoding", "identity").lower() != "identity"):
        raise CatalogError("GitHub не вернул полный файл. Попробуйте позже.")
    length = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding", "").lower()
    if length is None:
        if not catalog or transfer != "chunked":
            raise CatalogError("GitHub не указал размер файла.")
        expected = None
    elif transfer or not re.fullmatch(r"[1-9][0-9]{0,9}", length) or int(length) > limit:
        raise CatalogError("Недопустимый размер файла обновления.")
    else:
        expected = int(length)
    total = 0
    while True:
        _timeout(deadline)
        chunk = response.read1(min(65536, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise CatalogError("Превышен размер файла обновления.")
        stream.write(chunk)
    if not total or (expected is not None and total != expected):
        raise CatalogError("Файл обновления загружен не полностью.")


def _fetch(path, stream, limit, deadline, *, catalog=False):
    host = "api.github.com" if catalog else "github.com"
    while True:
        connection = http.client.HTTPSConnection(host, timeout=_timeout(deadline))
        try:
            connection.request("GET", path, headers=_HEADERS)
            with connection.getresponse() as response:
                if host == "github.com" and response.status in (301, 302, 303, 307, 308):
                    path = _cdn_path(response.getheader("Location", ""))
                    host = _CDN
                    continue
                _copy(response, stream, limit, deadline, catalog=catalog)
                return
        finally:
            connection.close()


def _notes(body):
    """Bounded plain text for textContent, never render the release's Markdown as HTML."""
    if not isinstance(body, str):
        return ""
    text = body[:4096].replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c)[0] != "C")
    text = re.sub(r"<[^<>\n]*>", "", text).replace("<", "").replace(">", "")
    text = re.sub(r"!?\[([^\[\]\n]*)\]\([^)\n]*\)", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    return text.replace("**", "").replace("`", "").strip()[:2000]


def _complete(assets, version):
    if not isinstance(assets, list):
        return False
    limits = _assets(version)
    seen = set()
    for asset in assets:
        if not isinstance(asset, dict):
            return False
        name, size = asset.get("name"), asset.get("size")
        if isinstance(name, str) and name in limits:
            if (name in seen or asset.get("state") != "uploaded"
                    or type(size) is not int or not 1 <= size <= limits[name]):
                return False
            seen.add(name)
    return seen == limits.keys()


def discover(current: str, channel: str) -> dict | None:
    """Select the highest newer complete release among GitHub's latest 100 releases."""
    best = order(current)
    if channel not in ("stable", "rc"):
        raise CatalogError("Неизвестный канал обновлений.")
    stream = io.BytesIO()
    try:
        _fetch(_CATALOG, stream, 3 * 1024 * 1024, time.monotonic() + 20, catalog=True)
        releases = json.loads(stream.getvalue().decode("utf-8"))
    except CatalogError:
        raise
    except _IO_ERRORS:
        raise CatalogError("Не удалось получить список выпусков Community.") from None
    if not isinstance(releases, list):
        raise CatalogError("Неверный формат списка выпусков Community.")
    result = None
    for release in releases:
        if not isinstance(release, dict) or release.get("draft") is not False:
            continue
        tag, date = release.get("tag_name"), release.get("published_at")
        if not isinstance(tag, str) or not tag.startswith("v") or not isinstance(date, str):
            continue
        version = tag[1:]
        try:
            candidate = order(version)
            datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
        is_rc = "-rc." in version
        if (candidate <= best or (channel == "stable" and is_rc)
                or release.get("prerelease") is not is_rc
                or not _complete(release.get("assets"), version)):
            continue
        best = candidate
        result = {"version": version, "notes": _notes(release.get("body")), "published_at": date}
    return result


def download(version: str, folder: Path) -> Path:
    """Download an untrusted release to a NEW directory. No extraction or execution."""
    order(version)
    try:
        folder.mkdir(mode=0o700, exist_ok=False)
    except OSError:
        raise CatalogError("Не удалось создать новый каталог для обновления.") from None
    created = []
    deadline = time.monotonic() + 120
    try:
        for name, limit in _assets(version).items():
            path = folder / name
            with path.open("xb") as stream:
                created.append(path)
                _fetch(f"/{_REPO}/releases/download/v{version}/{name}", stream, limit, deadline)
        return folder / f"ai-mail-agent-community-{version}.zip"
    except _IO_ERRORS as error:
        for path in created:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            folder.rmdir()
        if isinstance(error, CatalogError):
            raise
        raise CatalogError("Не удалось скачать файлы обновления Community.") from None
