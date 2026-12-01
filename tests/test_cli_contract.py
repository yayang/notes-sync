import json
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest
import requests
from typer.testing import CliRunner

from notes_sync.cli import app
from notes_sync.config.settings import get_settings
from notes_sync.infrastructure.sink.obsidian.path_resolver import ObsidianPathResolver


def install_services(monkeypatch):
    """Fake only external transports; run the actual CLI and every internal stage."""
    writes = []
    toggl_tokens = []
    real_client = httpx.Client
    day = date.today()

    def query(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False, "next_cursor": None})
        writes.append(request)
        return httpx.Response(200, json={"id": "created"})

    def toggl(url, **kwargs):
        toggl_tokens.append(kwargs["headers"]["Authorization"])
        response = requests.Response()
        response.status_code = 200
        response.headers['Date'] = format_datetime(datetime.now(timezone.utc), usegmt=True)
        if url.endswith('/me'):
            data = {'id': 1, 'timezone': 'UTC'}
        elif url.endswith('/workspaces'):
            data = [{'id': 1}]
        elif url.endswith('/time_entries'):
            data = []
        else:
            raise AssertionError(url)
        response._content = json.dumps(data).encode()
        return response

    def reports(url, **kwargs):
        toggl_tokens.append(kwargs['headers']['Authorization'])
        response = requests.Response()
        response.status_code = 200
        start = datetime.combine(day, datetime.min.time()).astimezone() + timedelta(hours=8)
        response._content = json.dumps([{
            'user_id': 1, 'description': 'work', 'tags': None,
            'time_entries': [{"id": 1, "start": start.isoformat(),
            "stop": (start + timedelta(hours=1)).isoformat(), "seconds": 3600}],
        }]).encode()
        return response

    def weather(url, **kwargs):
        if "air-quality" in url:
            return httpx.Response(200, json={"hourly": {"us_aqi": [10], "pm2_5": [1]}})
        return httpx.Response(200, json={"daily": {
            "weathercode": [0], "temperature_2m_max": [20], "temperature_2m_min": [10],
        }})

    monkeypatch.setattr(requests, "get", toggl)
    monkeypatch.setattr(requests, "post", reports)
    monkeypatch.setattr(httpx, "Client", lambda: real_client(transport=httpx.MockTransport(query)))
    monkeypatch.setattr(httpx, "get", weather)
    return writes, toggl_tokens


@pytest.mark.parametrize("command", ["run", "create-diary"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_uses_merged_settings_and_blocks_dry_run_writes(monkeypatch, tmp_path, command, dry_run):
    writes, toggl_tokens = install_services(monkeypatch)
    target = tmp_path / "json-vault"
    config = tmp_path / "my config.json"
    config.write_text(json.dumps({
        "NOTION_TOKEN": "json-notion", "NOTION_DATABASE_ID": "json-db",
        "TOGGL_API_TOKEN": "json-toggl", "OBSIDIAN_VAULT_PATH": str(target),
        "STEPS_DATA_FILE": None, "DRY_RUN": dry_run,
        "EARLIEST_SYNC_DATE": date.today().isoformat(),
    }))
    result = CliRunner().invoke(app, [command, "--config", str(config)])
    assert result.exit_code == 0, result.output
    target_file = ObsidianPathResolver(target).get_diary_path(date.today())
    assert target_file.exists() is not dry_run
    assert bool(writes) is not dry_run
    assert not list(Path(get_settings().OBSIDIAN_VAULT_PATH).rglob("*.md"))
    for request in writes:
        assert request.headers["Authorization"] == "Bearer json-notion"
        assert json.loads(request.content)["parent"]["database_id"] == "jsondb"
    if command == "run":
        from base64 import b64encode
        assert len(toggl_tokens) == 4
        assert set(toggl_tokens) == {"Basic " + b64encode(b"json-toggl:api_token").decode()}


def test_json_mock_source_avoids_toggl_transport(monkeypatch, tmp_path):
    _writes, tokens = install_services(monkeypatch)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"USE_MOCK_SOURCE": True, "DRY_RUN": True}))
    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert tokens == []


@pytest.mark.parametrize("command", ["run", "create-diary"])
def test_validation_errors_never_log_secret_inputs(tmp_path, caplog, command):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"TOGGL_API_TOKEN": {"token": "SYNTHETIC_SECRET_MARKER"}}))
    result = CliRunner().invoke(app, [command, "--config", str(config)])
    assert result.exit_code == 1
    assert "SYNTHETIC_SECRET_MARKER" not in result.output
    assert "SYNTHETIC_SECRET_MARKER" not in caplog.text
    assert "TOGGL_API_TOKEN" in caplog.text
