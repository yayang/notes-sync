"""Tests use synthetic configuration, independent of an operator's local .env."""

import json

import pytest

from notes_sync.config.settings import get_settings


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch, tmp_path):
    values = {
        "TOGGL_API_TOKEN": "test-toggl",
        "NOTION_TOKEN": "test-notion",
        "NOTION_DATABASE_ID": "test-database",
        "NOTION_DATA_SOURCE_ID": "",
        "OBSIDIAN_VAULT_PATH": str(tmp_path / "vault"),
        "STEPS_DATA_FILE": str(tmp_path / "steps.txt"),
        "CACHE_DIR": str(tmp_path / "cache"),
        "EARLIEST_SYNC_DATE": "2000-01-01",
        "DATE_ICON_BASE_URL": "https://example.invalid/icons/",
        "DRY_RUN": "false",
        "USE_MOCK_SOURCE": "false",
        "LOOKBACK_WINDOW_DAYS": "0",
        "LATITUDE": "31.2304",
        "LONGITUDE": "121.4737",
        "retry": json.dumps({"limit": 0, "delay": 0}),
        "log": json.dumps({"file_path": str(tmp_path / "app.log")}),
        "NOTES_SYNC_LOCK_DIR": str(tmp_path / "locks"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
