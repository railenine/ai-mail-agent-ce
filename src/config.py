from typing import Literal
import re

from pydantic import SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy.engine import URL, make_url
from pydantic import model_validator


class Settings(BaseSettings):
    # Database
    database_url: str = "sqlite+aiosqlite:///./mailagent.db"
    database_use_postgres: bool = False
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "mailagent"
    postgres_user: str = "mailuser"
    postgres_password: SecretStr = SecretStr("")
    
    # Mail
    imap_enabled: bool = False
    imap_move_enabled: bool = False
    imap_host: str = "imap.example.com"
    imap_port: int = 993
    imap_user: str = "user@example.com"
    imap_password: str = "changeme"
    mail_storage_path: str = "./mail-storage"
    mail_sync_on_start: bool = False
    mail_archive_index_profile: Literal["standard", "large"] = "standard"
    smtp_host: str = "smtp.example.com"
    smtp_port: int = 587
    smtp_user: str = "user@example.com"
    smtp_password: str = "changeme"
    smtp_from_address: str = ""
    smtp_auth_method: Literal["auto", "cram-md5"] = "auto"
    smtp_self_addresses: list[str] = []
    smtp_sent_folder: str = ""
    smtp_sent_copy_mode: Literal["append", "server"] = "append"
    
    # Optional Hermes assistant
    hermes_api_url: str = ""
    hermes_api_key: SecretStr = SecretStr("")
    hermes_background_learning_enabled: bool = False
    
    # App
    app_auth_enabled: bool = False
    app_setup_key: SecretStr = SecretStr("")
    app_auth_username: str = "admin"
    app_auth_password: SecretStr = SecretStr("")
    app_totp_secret: SecretStr = SecretStr("")
    app_totp_required: bool = False
    app_allowed_hosts: list[str] = ["127.0.0.1", "localhost"]
    app_trusted_proxies: list[str] = []
    app_aima_tls_dir: str = ""
    app_aima_tls_port: int = 18443
    app_aima_tls_container: bool = False
    secret_key: str = "changeme_secret_key"
    debug: bool = False

    @model_validator(mode="after")
    def validate_production_configuration(self):
        setup = self.app_setup_key.get_secret_value()
        if setup and (not self.app_auth_enabled or not re.fullmatch(r"[a-f0-9]{64}", setup) or self.debug):
            raise ValueError("Browser setup requires a fresh authenticated installation with debug disabled")
        if self.database_use_postgres:
            # The DSN property raises for an invalid PostgreSQL password. Keep
            # Settings constructible for config inspection and test tooling.
            pass
        seed = self.app_totp_secret.get_secret_value()
        if self.app_totp_required and not seed:
            raise ValueError("APP_TOTP_SECRET is required when APP_TOTP_REQUIRED is enabled")
        if seed and (not self.app_auth_enabled or not re.fullmatch(r"[A-Z2-7]{32}", seed)):
            raise ValueError("TOTP requires panel authentication and a 32-character uppercase Base32 secret")
        if self.app_auth_enabled:
            password = self.app_auth_password.get_secret_value()
            if not self.app_auth_username.strip() or ":" in self.app_auth_username or not self.app_auth_username.isascii():
                raise ValueError("APP_AUTH_USERNAME must be a non-empty ASCII value without ':'")
            if len(password.strip()) < 16 or not password.isascii():
                raise ValueError("APP_AUTH_PASSWORD must contain at least 16 ASCII characters")
        if self.imap_move_enabled and not self.imap_enabled:
            raise ValueError("IMAP_MOVE_ENABLED requires IMAP_ENABLED")
        if self.imap_enabled:
            if not self.imap_host.strip() or self.imap_host == "imap.example.com":
                raise ValueError("Set IMAP_HOST when IMAP_ENABLED is true")
            if not self.imap_user.strip() or self.imap_user == "user@example.com":
                raise ValueError("Set IMAP_USER when IMAP_ENABLED is true")
            if not self.imap_password.strip() or self.imap_password == "changeme":
                raise ValueError("Set IMAP_PASSWORD when IMAP_ENABLED is true")
        return self
    
    @property
    def panel_totp_enabled(self) -> bool:
        return bool(self.app_totp_secret.get_secret_value())

    @property
    def database_dsn(self) -> URL:
        if not self.database_use_postgres:
            return make_url(self.database_url)

        password = self.postgres_password.get_secret_value()
        if not password.strip() or password == "changeme":
            raise ValueError("Set a non-default POSTGRES_PASSWORD when DATABASE_USE_POSTGRES is enabled")
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
    
    class Config:
        hide_input_in_errors = True
        env_file = ".env"
        extra = "ignore"


settings = Settings()
