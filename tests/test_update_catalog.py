"""Synthetic GitHub responses only. No live network, mail or signature keys."""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("update_catalog", ROOT / "src/api/update_catalog.py")
catalog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(catalog)
CDN = "https://release-assets.githubusercontent.com/github-production-release-asset/42/fade-10?q=1"


class Reply(io.BytesIO):
    def __init__(self, data=b"", status=200, **headers):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data)), **headers}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


@pytest.fixture(autouse=True)
def remote(monkeypatch):
    calls, replies = [], []

    class Connection:
        def __init__(self, host, timeout):
            self.host = host
            assert 0 < timeout <= 10

        def request(self, method, path, headers):
            assert method == "GET"
            assert set(headers) == {"User-Agent", "Accept-Encoding"}
            calls.append((self.host, path))

        def getresponse(self):
            item = replies.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        def close(self):
            pass

    monkeypatch.setattr(catalog.http.client, "HTTPSConnection", Connection)
    return calls, replies


def release(version="1.0.0", **fields):
    return {"draft": False, "prerelease": "-rc." in version, "tag_name": f"v{version}",
            "published_at": "2026-01-02T03:04:05Z",
            "assets": [{"name": name, "state": "uploaded", "size": 20,
                        "browser_download_url": "https://wrong.invalid/file"}
                       for name in [f"ai-mail-agent-community-{version}.zip", "SHA256SUMS",
                                    "SHA256SUMS.sig"]], **fields}


def listing(*items):
    return Reply(json.dumps(items).encode(), **{"Content-Length": None, "Transfer-Encoding": "chunked"})


def test_order_and_channels(remote):
    calls, replies = remote
    versions = ["0.9.9", "0.10.0-rc.2", "0.10.0-rc.10", "0.10.0", "1.0.0-rc.1"]
    assert sorted(reversed(versions), key=catalog.order) == versions
    items = [release(v) for v in reversed(versions)]
    replies.extend(listing(*items) for _ in range(5))
    assert catalog.discover("0.8.0", "stable")["version"] == "0.10.0"
    assert catalog.discover("0.10.0", "rc")["version"] == "1.0.0-rc.1"
    assert catalog.discover("0.10.0-rc.10", "stable")["version"] == "0.10.0"
    assert catalog.discover("0.10.0", "stable") is None
    assert catalog.discover("1.0.0-rc.2", "rc") is None
    assert set(calls) == {("api.github.com", "/repos/railenine/ai-mail-agent-ce/releases?per_page=100")}


@pytest.mark.parametrize("bad", [None, "v1.0.0", "01.2.3", "1.0", "1.0.0-rc.0", "1.2.3-rc.02",
                                 "1.0.0/../other", "1.0.0\n", "1.2.3+build", "1.2.1٣", "1"*61 + ".0.0"])
def test_invalid_versions_never_make_requests(bad, remote, tmp_path):
    with pytest.raises(catalog.CatalogError):
        catalog.download(bad, tmp_path / "new")
    with pytest.raises(catalog.CatalogError):
        catalog.discover(bad, "rc")
    with pytest.raises(catalog.CatalogError):
        catalog.discover("0.1.0", "nightly")
    assert not remote[0] and not list(tmp_path.iterdir())


def test_catalog_skips_invalid_incomplete_and_duplicate_assets(remote):
    assets = release()["assets"]
    items = [None, release(draft=True), release(prerelease=True), release("2.0.0-rc.1", prerelease=False),
             release(tag_name="1.0.0"), release(tag_name="vrelease"), release(published_at="tomorrow"),
             release(assets=assets[1:]), release(assets=assets[:-1]), release(assets=assets + assets),
             release(assets=[dict(assets[0], size=64 * 1024**2 + 1), *assets[1:]]),
             release(assets=[dict(assets[0], state="new"), *assets[1:]])]
    remote[1].append(listing(*items))
    assert catalog.discover("0.9.0", "rc") is None


def test_untrusted_notes_are_bounded_plain_text(remote):
    remote[1].append(listing(release(body="## **Обзор**\r\n[x](file:///tmp)<img src=x>\u202e\x00" + "!"*8000)))
    result = catalog.discover("0.1.0", "stable")
    assert result == {"version": "1.0.0", "notes": "Обзор\nx".ljust(2000, "!"),
                      "published_at": "2026-01-02T03:04:05Z"}


def test_download_fixed_paths_and_siblings(remote, tmp_path):
    calls, replies = remote
    folder = tmp_path / "new"
    data = {"SHA256SUMS": b"sums", "SHA256SUMS.sig": b"signature",
            "ai-mail-agent-community-1.0.0-rc.2.zip": b"untrusted bytes"}
    for payload in data.values():
        replies.extend([Reply(status=302, Location=CDN), Reply(payload)])
    archive = catalog.download("1.0.0-rc.2", folder)
    assert archive == folder / "ai-mail-agent-community-1.0.0-rc.2.zip"
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == data
    assert calls[::2] == [("github.com", "/railenine/ai-mail-agent-ce/releases/download/v1.0.0-rc.2/" + name)
                          for name in data]
    assert calls[1::2] == [("release-assets.githubusercontent.com",
                            "/github-production-release-asset/42/fade-10?q=1")] * 3


@pytest.mark.parametrize("url", [
    "https://wrong.invalid/github-production-release-asset/42/fade",
    CDN.replace("https:", "http:"), CDN.replace(".com/", ".com.wrong.invalid/"),
    CDN.replace(".com/", ".com@wrong.invalid/"), CDN.replace(".com/", ".com:443/"),
    CDN.replace("/42/", "/../"), CDN + "\r\nOther: x", "/relative/path",
])
def test_refuse_arbitrary_redirects(url, remote, tmp_path):
    calls, replies = remote
    replies.append(Reply(status=302, Location=url))
    with pytest.raises(catalog.CatalogError) as error:
        catalog.download("1.0.0", tmp_path / "new")
    assert len(calls) == 1 and not list(tmp_path.iterdir())
    assert url not in str(error.value)


def test_no_second_redirect_no_catalog_redirect(remote, tmp_path):
    calls, replies = remote
    replies.extend(Reply(status=307, Location=CDN) for _ in range(3))
    with pytest.raises(catalog.CatalogError):
        catalog.discover("1.0.0", "stable")
    assert len(calls) == 1
    with pytest.raises(catalog.CatalogError):
        catalog.download("1.0.0", tmp_path / "new")
    assert len(calls) == 3 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("last", [
    Reply(b"partial", **{"Content-Length": "20"}), Reply(b"small", status=206),
    Reply(b"small", **{"Content-Length": str(64 * 1024**2 + 1)}),
    Reply(b"small", **{"Content-Range": "bytes 0-4/10"}),
    Reply(b"small", **{"Content-Encoding": "gzip"}), Reply(b""),
    Reply(b"small", **{"Content-Length": None, "Transfer-Encoding": "chunked"}),
    TimeoutError(CDN), catalog.http.client.IncompleteRead(b"partial"),
])
def test_partial_or_oversized_download_leaves_no_files(last, remote, tmp_path):
    remote[1].extend([Reply(b"checksums"), Reply(b"signature"), last])
    with pytest.raises(catalog.CatalogError) as error:
        catalog.download("1.0.0", tmp_path / "new")
    assert CDN not in str(error.value)
    assert not list(tmp_path.iterdir())


def test_existing_directories_are_never_used(remote, tmp_path):
    for occupied in (False, True):
        if occupied:
            (tmp_path / "SHA256SUMS").write_bytes(b"keep")
        with pytest.raises(catalog.CatalogError):
            catalog.download("1.0.0", tmp_path)
    assert not remote[0] and (tmp_path / "SHA256SUMS").read_bytes() == b"keep"


def test_bad_catalog_and_deadline(remote, monkeypatch):
    calls, replies = remote
    replies.extend([Reply(b"{}"), Reply(b"not-json"), Reply(b"[]", status=403), listing()])
    for _ in range(3):
        with pytest.raises(catalog.CatalogError):
            catalog.discover("0.1.0", "stable")
    ticks = iter([0, 1, 21])
    monkeypatch.setattr(catalog, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(catalog.CatalogError, match="Время"):
        catalog.discover("0.1.0", "stable")
    assert len(calls) == 4
