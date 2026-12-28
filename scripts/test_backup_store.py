"""Synthetic archives only. No Docker, network or real mail."""
import hashlib
import io
import json
import os
import secrets
import shutil
import stat
import tarfile

import pytest

import backup_store as store

VERSION = "0.15.0"


@pytest.fixture
def folders(tmp_path):
    result = tmp_path / "host", tmp_path / "disk", tmp_path / "portable"
    for path in result:
        path.mkdir(mode=0o700)
    return result


def pack(*entries, fmt=tarfile.GNU_FORMAT):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=fmt) as tar:
        for name, kind in entries:
            item = tarfile.TarInfo(name)
            item.type = kind
            payload = b"synthetic mail" if item.isfile() else b""
            if item.issym() or item.islnk():
                item.linkname = "archive"
            item.size = len(payload)
            tar.addfile(item, io.BytesIO(payload))
    return out.getvalue()


def checks(path):
    data = {n: hashlib.sha256((path / n).read_bytes()).hexdigest() for n in store.PAYLOAD}
    (path / "checksums.json").write_text(json.dumps(data), "utf8")


def populate(path, archive=None, dump=b"PGDMP" + bytes(range(255))):
    if archive is None:
        archive = pack(("./", tarfile.DIRTYPE), ("./ab/", tarfile.DIRTYPE),
                       ("./ab/letter.eml", tarfile.REGTYPE), ("./.personal/a", tarfile.REGTYPE),
                       ("./attachments/1/" + "x" * 150, tarfile.REGTYPE))
    (path / "archive.tar").write_bytes(archive)
    (path / "database.dump").write_bytes(dump)
    (path / ".env").write_bytes(b"TEST=synthetic\n")
    checks(path)


def backup(folder, secret, reason="manual", archive=None):
    with store.stage(folder) as tmp:
        populate(tmp, archive=archive)
        assert not store.catalog(folder, secret)
        info = store.publish(tmp, secret, VERSION, reason)
    return folder / info["id"], info


def test_transfer_with_separate_recovery_key_and_checked_staging(folders):
    host, disk, portable = folders
    secret = store.key(host, create=True)
    path, info = backup(disk, secret, "scheduled")
    assert set(info) == {"id", "created", "version", "reason", "bytes", "valid"}
    assert info["valid"] and info["created"] > 0 and info["version"] == VERSION and info["reason"] == "scheduled"
    assert info["bytes"] == sum((path / name).stat().st_size for name in store.FILES)
    assert store.verify(path, secret) == info
    assert [info] == store.catalog(disk, secret)
    assert set(p.name for p in path.iterdir()) == set(store.CONTENTS)
    assert len(secret) == 32 and secret == store.key(host) == store.key(host, create=True)
    keyfile = portable / "Community-Recovery.key"
    store.export_key(secret, keyfile)
    if os.name == "posix":
        assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    transferred = portable / path.name
    shutil.copytree(path, transferred)
    with store.verified_copy(transferred, store.read_key(keyfile), host) as local:
        assert local.name == path.name and local.is_relative_to(host)
        (transferred / ".env").unlink()
        assert store.verify(local, secret) == info
        assert (local / ".env").read_text() == "TEST=synthetic\n"
    assert not local.exists()
    assert [p.name for p in host.iterdir()] == ["backup.key"]
    with pytest.raises(store.BackupError):
        with store.verified_copy(transferred, secret, host):
            pytest.fail("A missing file was accepted")
    assert [p.name for p in host.iterdir()] == ["backup.key"]


def test_no_overwrites_no_key_regeneration_and_no_secrets_in_metadata(folders):
    host, disk, _ = folders
    with pytest.raises(store.BackupError):
        store.key(host)
    secret = store.key(host, create=True)
    path, info = backup(disk, secret)
    with pytest.raises(store.BackupError):
        store.export_key(secrets.token_bytes(32), host / "backup.key")
    assert store.key(host) == secret
    (host / "backup.key").write_bytes(b"broken")
    with pytest.raises(store.BackupError):
        store.key(host, create=True)
    assert (host / "backup.key").read_bytes() == b"broken"
    for obj in ((path / "manifest.json").read_bytes(), json.dumps(info).encode()):
        assert b"synthetic" not in obj and secret not in obj and secret.hex().encode() not in obj
    wrong = secrets.token_bytes(32)
    assert not store.catalog(disk, wrong)[0]["valid"]
    with pytest.raises(store.BackupError):
        store.verify(path, wrong)


def test_restore_needs_private_staging_space_and_leaves_no_partial_files(folders, monkeypatch):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    path, _ = backup(disk, secret)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: type("Usage", (), {"free": 1})())
    with pytest.raises(store.BackupError, match="Недостаточно места"):
        with store.verified_copy(path, secret, host):
            pytest.fail("No space for private staging")
    assert [p.name for p in host.iterdir()] == ["backup.key"]
    assert store.verify(path, secret)["valid"]


@pytest.mark.parametrize("target", store.CONTENTS)
def test_all_files_are_covered_and_same_size_tampering_is_detected(folders, target):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    path, _ = backup(disk, secret)
    item = path / target
    previous = item.read_bytes()
    item.write_bytes(previous[:-1] + bytes([previous[-1] ^ 1]))
    with pytest.raises(store.BackupError):
        store.verify(path, secret)
    with pytest.raises(store.BackupError):
        with store.verified_copy(path, secret, host):
            pytest.fail("Corrupt file reached restore")
    item.unlink()
    assert not store.catalog(disk, secret)[0]["valid"]


def test_manifest_cannot_be_substituted_rewritten_or_renamed(folders):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    path, _ = backup(disk, secret)
    (path / ".env").write_bytes(b"TEST=altered!!\n")
    checks(path)
    body = json.loads((path / "manifest.json").read_bytes())
    for name in (".env", "checksums.json"):
        raw = (path / name).read_bytes()
        body["files"][name] = dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    (path / "manifest.json").write_bytes(store._canonical(body))
    assert not store.catalog(disk, secret)[0]["valid"]
    with pytest.raises(store.BackupError):
        store.verify(path, secret)
    with store.stage(disk) as tmp:
        populate(tmp)
        info = store.publish(tmp, secret, VERSION)
    healthy = disk / info["id"]
    assert store.catalog(disk, secret, 1) == [info]
    moved = healthy.rename(disk / secrets.token_hex(16))
    with pytest.raises(store.BackupError):
        store.verify(moved, secret)


@pytest.mark.parametrize("entries", [
    [("../escape", tarfile.REGTYPE)], [("/absolute", tarfile.REGTYPE)], [("a/../../b", tarfile.REGTYPE)],
    [("C:/escape", tarfile.REGTYPE)], [(r"..\escape", tarfile.REGTYPE)], [("a//b", tarfile.REGTYPE)],
    [("archive", tarfile.SYMTYPE)], [("archive", tarfile.LNKTYPE)], [("dev", tarfile.CHRTYPE)],
    [("fifo", tarfile.FIFOTYPE)], [("disk", tarfile.BLKTYPE)], [("a", tarfile.REGTYPE), ("./a", tarfile.REGTYPE)],
    [("a", tarfile.REGTYPE), ("a/b", tarfile.REGTYPE)], [("a/b", tarfile.REGTYPE), ("a", tarfile.REGTYPE)],
])
def test_tar_paths_links_duplicates_and_special_files_are_rejected(folders, entries):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    with pytest.raises(store.BackupError):
        backup(disk, secret, archive=pack(*entries))
    assert not list(disk.iterdir())


def test_empty_volume_unicode_pax_and_large_dump(folders):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    for archive in (pack(("./", tarfile.DIRTYPE)), pack(("./письмо", tarfile.REGTYPE), fmt=tarfile.PAX_FORMAT)):
        with store.stage(disk) as tmp:
            populate(tmp, archive, b"PGDMP" + bytes(3 * store.BLOCK))
            info = store.publish(tmp, secret, VERSION)
        assert store.verify(disk / info["id"], secret) == info
    assert len(store.catalog(disk, secret)) == 2


def test_no_partial_publication_or_trailing_archive_data(folders):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    tar = pack(("a", tarfile.REGTYPE))
    for corrupt in (tar[:1024], tar[:1536], tar[:-1], tar + b"hidden", tar + tar, b"X" * 4096):
        with pytest.raises(store.BackupError):
            backup(disk, secret, archive=corrupt)
    with pytest.raises(store.BackupError):
        with store.stage(disk) as tmp:
            populate(tmp, dump=b"wrong")
            store.publish(tmp, secret, VERSION)
    with pytest.raises(RuntimeError):
        with store.stage(disk) as tmp:
            populate(tmp)
            raise RuntimeError("interrupted")
    assert not list(disk.iterdir())


def test_links_never_read_an_external_key_or_dump(folders):
    host, disk, portable = folders
    secret = store.key(host, create=True)
    other = portable / "key.key"
    os.link(host / "backup.key", other)
    with pytest.raises(store.BackupError):
        store.read_key(other)
    other.unlink()
    path, _ = backup(disk, secret)
    os.link(path / "database.dump", portable / "copy.dump")
    with pytest.raises(store.BackupError):
        store.verify(path, secret)
    if os.name == "posix":
        (portable / "sym").symlink_to(host, target_is_directory=True)
        with pytest.raises(store.BackupError):
            store.read_key(portable / "sym" / "backup.key")
        disk.chmod(0o755)
        with pytest.raises(store.BackupError):
            with store.stage(disk):
                pytest.fail("Shared directory received private data")


def test_catalog_rejects_unexpected_files_and_bad_json(folders):
    host, disk, _ = folders
    secret = store.key(host, create=True)
    path, _ = backup(disk, secret)
    extra = path / "untrusted"
    extra.touch()
    assert not store.catalog(disk, secret)[0]["valid"]
    extra.unlink()
    for data in (b"{", b"[]", b'{"a":NaN}', b"z" * 4097, b"\xff"):
        (path / "manifest.json").write_bytes(data)
        assert not store.catalog(disk, secret)[0]["valid"]
        with pytest.raises(store.BackupError):
            store.verify(path, secret)
