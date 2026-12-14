import os

import pytest

from src.config import settings
from src.mail.owner_work_profile import MAX_BYTES, read_owner_work_profile, save_owner_work_profile


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    return tmp_path


def test_owner_profile_roundtrip_replace_and_account_isolation(storage, monkeypatch):
    assert read_owner_work_profile() == {}
    save_owner_work_profile(b'{"name":" Test ","duties":["Coordinate deliveries"]}')
    assert read_owner_work_profile() == {"name": "Test", "duties": ["Coordinate deliveries"]}
    with monkeypatch.context() as context:
        context.setattr(settings, "imap_user", "another@example.test")
        assert read_owner_work_profile() == {}
    with pytest.raises(ValueError):
        save_owner_work_profile(b'{"preferences":["header\\ncommand"]}')
    assert read_owner_work_profile()["name"] == "Test"
    save_owner_work_profile(b'{}')
    assert read_owner_work_profile() == {}


@pytest.mark.parametrize("data", [b'{"password":"secret"}', b'{"role":12}', b' ' * (MAX_BYTES + 1)])
def test_invalid_profile_not_written(storage, data):
    with pytest.raises(ValueError):
        save_owner_work_profile(data)
    assert not list(storage.iterdir())


def test_invalid_local_file_does_not_log_its_content(storage, caplog):
    save_owner_work_profile(b'{"name":"Test"}')
    profile, = storage.iterdir()
    profile.write_text("invalid PRIVATE CONTENT")
    assert read_owner_work_profile() == {}
    assert "PRIVATE CONTENT" not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="Unix profile access modes")
def test_world_readable_or_symlink_profile_excluded(storage):
    save_owner_work_profile(b'{"name":"Test"}')
    profile, = storage.iterdir()
    assert profile.stat().st_mode & 0o777 == 0o600
    profile.chmod(0o644)
    assert read_owner_work_profile() == {}
    profile.chmod(0o600)
    original = profile.rename(storage / "original")
    profile.symlink_to(original)
    assert read_owner_work_profile() == {}
