from functools import lru_cache
import os
from pathlib import Path
from typing import Optional
from uuid import UUID

from datetime import date

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_LOG_DIR = Path(
    os.environ.get(
        "NOTES_SYNC_LOG_DIR",
        Path.home() / "Library" / "Logs" / "notes-sync",
    )
)


class RetryConfig(BaseModel):
    limit: int = Field(default=2, ge=0, le=10)
    delay: int = Field(default=10, ge=0, le=60)


class LogConfig(BaseModel):
    file_path: str = str(DEFAULT_LOG_DIR / "notes_sync.log")
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 5


class GlobalSettings(BaseSettings):
    # Sync Defaults
    LOOKBACK_WINDOW_DAYS: int = Field(default=0, ge=0)
    DRY_RUN: bool = False
    USE_MOCK_SOURCE: bool = False

    # Secrets (Loaded from .env automatically)
    TOGGL_API_TOKEN: str
    NOTION_TOKEN: str
    NOTION_DATABASE_ID: str
    NOTION_DATA_SOURCE_ID: str | None = None

    # Paths (Default values, scan from env first)
    # Default to None to allow Optional behavior or Pydantic validation
    OBSIDIAN_VAULT_PATH: Path
    STEPS_DATA_FILE: Optional[Path] = None

    # 安全守卫：最早同步日期
    # 脚本遇到这一天(含)之前的日期，会直接跳过，防止污染历史数据。
    EARLIEST_SYNC_DATE: str

    retry: RetryConfig = Field(default_factory=RetryConfig)
    log: LogConfig = Field(default_factory=LogConfig)
    CACHE_DIR: Path = PROJECT_ROOT / ".cache"

    DATE_ICON_BASE_URL: str

    # Location for Weather
    LATITUDE: float = 31.2304
    LONGITUDE: float = 121.4737

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @field_validator("EARLIEST_SYNC_DATE")
    @classmethod
    def validate_earliest_date(cls, value: str) -> str:
        date.fromisoformat(value)
        return value

    @field_validator("NOTION_DATA_SOURCE_ID")
    @classmethod
    def validate_notion_data_source(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        try:
            return str(UUID(value.strip()))
        except ValueError as error:
            raise ValueError("Notion data source ID must be a UUID") from error


@lru_cache()
def get_settings():
    return GlobalSettings()
