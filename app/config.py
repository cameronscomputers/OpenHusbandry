"""Application configuration loaded from environment variables."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Reptile Keeper"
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

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'keeper.db'}"

    @property
    def photos_dir(self) -> Path:
        return self.data_dir / "photos"


@lru_cache
def get_settings() -> Settings:
    return Settings()
