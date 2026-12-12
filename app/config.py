"""Application configuration loaded from environment variables."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Bump on every release; displayed in the footer and Settings → System/About,
# and compared against GitHub releases by the update checker.
APP_VERSION = "1.1.0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "OpenHusbandry"
    # All state lives under DATA_DIR (keeper.db + photos/). Backups = copy that directory.
    data_dir: Path = Path("data")
    # Signs session cookies (itsdangerous). Regenerate with: openssl rand -hex 32
    secret_key: str = "insecure-dev-key"
    # One-time admin bootstrap: only used on first boot when the DB has zero users.
    admin_email: str | None = None
    admin_password: str | None = None
    # Self-registration gate; admin-created accounts by default.
    allow_registration: bool = False
    # Viewer timezone for rendering (storage is always UTC).
    tz: str = "America/Toronto"
    # --- Email (password-reset OTP) -------------------------------------
    # Leave SMTP_HOST empty to disable the forgot-password flow; the login
    # page then tells users to ask an admin for a password reset. When set,
    # these are the fallback defaults for Settings → Email (the admin UI can
    # override them; the password is Fernet-encrypted at rest there).
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'keeper.db'}"

    @property
    def photos_dir(self) -> Path:
        return self.data_dir / "photos"


@lru_cache
def get_settings() -> Settings:
    return Settings()
