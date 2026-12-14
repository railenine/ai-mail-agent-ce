import pytest

from src.config import Settings


def test_postgres_mode_overrides_the_local_sqlite_url():
    settings = Settings(
        _env_file=None,
        database_use_postgres=True,
        database_url="sqlite+aiosqlite:///./mailagent.db",
        postgres_host="db",
        postgres_user="mailuser",
        postgres_db="mailagent",
        postgres_password="fake-test-password%@:/",
    )
    dsn = settings.database_dsn
    assert dsn.drivername == "postgresql+asyncpg"
    assert (dsn.host, dsn.username, dsn.database) == ("db", "mailuser", "mailagent")
    assert dsn.password == "fake-test-password%@:/"
    assert dsn.password not in str(dsn)


@pytest.mark.parametrize("password", ["", "changeme"])
def test_postgres_mode_rejects_missing_and_placeholder_passwords(password):
    settings = Settings(_env_file=None, database_use_postgres=True, postgres_password=password)
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        _ = settings.database_dsn
