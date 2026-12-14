"""Check smoke isolation without contacting a Docker daemon."""

import pytest

from scripts import smoke_compose


def test_smoke_pins_compose_file_and_filters_parent_env(monkeypatch):
    monkeypatch.setenv("COMPOSE_FILE", "unrelated-compose.yml")
    monkeypatch.setenv("IMAP_ENABLED", "true")
    monkeypatch.setenv("IMAP_PASSWORD", "synthetic-sentinel")

    class Checked(Exception):
        pass

    def check(args, *, env, **kwargs):
        assert args[:4] == ["docker", "compose", "-f", str(smoke_compose.ROOT / "docker-compose.yml")]
        assert args[args.index("-p") + 1].startswith("mail-smoke-")
        assert "COMPOSE_FILE" not in env and "IMAP_PASSWORD" not in env
        assert env["IMAP_ENABLED"] == "false"
        assert env["APP_ENV_FILE"] == args[args.index("--env-file") + 1]
        raise Checked

    monkeypatch.setattr(smoke_compose.subprocess, "run", check)
    with pytest.raises(Checked):
        smoke_compose.main()
