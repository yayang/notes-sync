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
from notes_sync.infrastructure.sink.obsidian.document import parse_document
from notes_sync.infrastructure.sink.obsidian.path_resolver import ObsidianPathResolver


def install_services(monkeypatch, *, weather_readings=None, incomplete_report=False):
    """Fake only external transports; run the actual CLI and every internal stage."""
    writes = []
    toggl_tokens = []
    real_client = httpx.Client
    day = date.today()
    page = {"id": "created", "properties": {}}

    def query(request):
        if request.method == "GET":
            return httpx.Response(200, json={
                "parent": {"type": "database_id", "database_id": "jsondb"},
                "properties": {"Status": {"type": "select"}},
            })
        if request.url.path.endswith("/query"):
            results = [page] if page["properties"] else []
            return httpx.Response(200, json={"results": results, "has_more": False})
        writes.append(request)
        page["properties"].update(json.loads(request.content)["properties"])
        return httpx.Response(200, json=page)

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
        intervals = [{
            "id": 1, "start": start.isoformat(),
            "stop": (start + timedelta(hours=1)).isoformat(), "seconds": 3600,
        }]
        if incomplete_report:
            intervals.append({"id": 2, "start": start.isoformat()})
        response._content = json.dumps([{
            'user_id': 1, 'description': 'work', 'tags': None,
            'time_entries': intervals,
        }]).encode()
        return response

    def weather(url, *, params, **kwargs):
        if "air-quality" in url:
            hourly = weather_readings if weather_readings is not None else {"us_aqi": [10], "pm2_5": [1]}
            payload = {"hourly": hourly}
        else:
            payload = {"daily": {
                "time": [params["start_date"]], "weathercode": [0],
                "temperature_2m_max": [20], "temperature_2m_min": [10],
            }}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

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


@pytest.mark.parametrize("command", ["run", "create-diary", "validate-config"])
def test_validation_errors_never_log_secret_inputs(tmp_path, caplog, command):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"TOGGL_API_TOKEN": {"token": "SYNTHETIC_SECRET_MARKER"}}))
    result = CliRunner().invoke(app, [command, "--config", str(config)])
    assert result.exit_code == 1
    assert "SYNTHETIC_SECRET_MARKER" not in result.output
    assert "SYNTHETIC_SECRET_MARKER" not in caplog.text
    assert "TOGGL_API_TOKEN" in caplog.text


@pytest.mark.parametrize("command", ["run", "create-diary"])
def test_cli_skips_dates_before_earliest_sync_date(monkeypatch, tmp_path, command):
    writes, tokens = install_services(monkeypatch)
    target = tmp_path / "json-vault"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "EARLIEST_SYNC_DATE": (date.today() + timedelta(days=1)).isoformat(),
        "OBSIDIAN_VAULT_PATH": str(target),
    }))

    result = CliRunner().invoke(app, [command, "--config", str(config)])

    assert result.exit_code == 0, result.exception
    assert writes == tokens == []
    assert not target.exists()


def test_cli_refuses_incomplete_toggl_snapshot_before_writing(monkeypatch, tmp_path):
    writes, _tokens = install_services(monkeypatch, incomplete_report=True)
    target = tmp_path / "json-vault"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "EARLIEST_SYNC_DATE": date.today().isoformat(),
        "OBSIDIAN_VAULT_PATH": str(target),
    }))

    result = CliRunner().invoke(app, ["run", "--config", str(config)])

    assert result.exit_code == 1
    assert writes == []
    assert not target.exists()


def test_cli_preserves_missing_weather_readings_and_writes_real_zero(monkeypatch, tmp_path):
    readings = {}
    writes, _tokens = install_services(monkeypatch, weather_readings=readings)
    target = tmp_path / "json-vault"
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "EARLIEST_SYNC_DATE": date.today().isoformat(),
        "OBSIDIAN_VAULT_PATH": str(target),
    }))
    diary = ObsidianPathResolver(target).get_diary_path(date.today())
    for aqi, pm25, stored in [(10, 1, (10, 1)), (None, None, (10, 1)), (0, 0, (0, 0))]:
        readings.update(us_aqi=[aqi], pm2_5=[pm25])
        result = CliRunner().invoke(app, ["run", "--config", str(config)])
        assert result.exit_code == 0, result.exception

        metadata, _ = parse_document(diary.read_text())
        assert (metadata["air_quality"], metadata["pm2.5"]) == stored
        props = json.loads(writes[-1].content)["properties"]
        if aqi is None:
            assert "Air Quality" not in props
            assert "PM2.5" not in props
        else:
            assert (props["Air Quality"]["number"], props["PM2.5"]["number"]) == stored


def test_cli_creates_diary_in_configured_notion_data_source(monkeypatch, tmp_path):
    writes, _tokens = install_services(monkeypatch)
    config = tmp_path / "config.json"
    source_id = "a1b2c3d4-1111-2222-3333-444455556666"
    config.write_text(json.dumps({
        "NOTION_DATABASE_ID": "json-db",
        "NOTION_DATA_SOURCE_ID": source_id,
    }))

    result = CliRunner().invoke(app, ["create-diary", "--config", str(config)])

    assert result.exit_code == 0, result.exception
    assert len(writes) == 1
    assert json.loads(writes[0].content)["parent"]["data_source_id"] == source_id.replace("-", "")


@pytest.mark.parametrize(("source_id", "exit_code"), [("  ", 0), ("---", 1), ("path/query", 1)])
def test_config_validation_checks_the_optional_data_source_id(tmp_path, source_id, exit_code):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"NOTION_DATA_SOURCE_ID": source_id}))

    result = CliRunner().invoke(app, ["validate-config", "--config", str(config)])

    assert result.exit_code == exit_code
    assert ("Configuration is valid." in result.output) is (exit_code == 0)


@pytest.mark.parametrize(("divider", "old_timeline"), [
    ("***", "- 09:00-10:00: obsolete row\r\n\r\n"),
    ("___", "- 09:00-10:00: obsolete row\r\n\r\n"),
    ("---", ""),
])
@pytest.mark.parametrize("manual_variant", ["prose", "headings", "open_fence"])
def test_cli_preserves_legacy_schedule_after_thematic_break(
    monkeypatch, tmp_path, divider, old_timeline, manual_variant,
):
    install_services(monkeypatch)
    day = date.today()
    target = tmp_path / "vault"
    path = ObsidianPathResolver(target).get_diary_path(day)
    path.parent.mkdir(parents=True)
    manual = f"{divider}\r\n\r\n手写安排。\n\n"
    if manual_variant != "prose":
        manual += "## 📊 Statistics\r\n后续计划。\r\n\r\n## Time Entries\r\n"
    manual += "- 18:00-19:00: 发布跟进\r\n"
    if manual_variant == "open_fence":
        manual += "\r\n~~~text\r\n正文到此结束。"
    expected_tail = manual.encode()
    path.write_bytes((
        f"---\r\ndate: {day}\r\n---\r\n# diary\r\n\r\n"
        "## 📊 Statistics\r\n🎯 专注(1.0h)\r\n\r\n## Time Entries\r\n"
        + old_timeline
    ).encode() + expected_tail)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({
        "EARLIEST_SYNC_DATE": day.isoformat(),
        "OBSIDIAN_VAULT_PATH": str(target),
    }))

    first_tail = None
    for _ in range(2):
        result = CliRunner().invoke(app, ["run", "--config", str(config)])
        assert result.exit_code == 0, result.exception
        managed, tail = path.read_bytes().split(b"<!-- notes-sync:generated:end -->")
        assert b"- 08:00-09:00: work" in managed
        assert b"obsolete row" not in managed
        assert tail.endswith(expected_tail) and tail.count(expected_tail) == 1
        if first_tail is not None:
            assert tail == first_tail
        first_tail = tail


@pytest.mark.parametrize("source_description", ["multiline", "heading", "edited", "inline", "manual_note"])
def test_cli_migrates_legacy_toggl_divider_only_with_raw_source_evidence(
    monkeypatch, tmp_path, source_description,
):
    from notes_sync.infrastructure.sources.toggl.mock_source import TogglMockSource

    install_services(monkeypatch)
    original_fetch = TogglMockSource._do_fetch
    continuation = "### Toggl subheading\n\n" if source_description == "heading" else ""
    original_description = f"Coding Feature X\n\n***\n\n{continuation}Checklist from Toggl."
    description = {
        "edited": "Coding Feature X",
        "inline": "Coding Feature X  ***  Checklist from Toggl.",
    }.get(source_description, original_description)

    def fetch(source, start, end):
        rows = original_fetch(source, start, end)
        for row in rows:
            if row["description"] == "Coding Feature X":
                row["description"] = description
        return rows

    monkeypatch.setattr(TogglMockSource, "_do_fetch", fetch)
    day = date.today()
    vault = tmp_path / "vault"
    path = ObsidianPathResolver(vault).get_diary_path(day)
    path.parent.mkdir(parents=True)
    manual = b"___\r\n\r\nManual plan.\r\n\r\n- 18:00-19:00: Family timeline.\r\n"
    original = (
        f"---\ndate: {day}\n---\n# Diary\n\n## 📊 Statistics\n🎯 专注(4.0h)\n\n"
        f"## Time Entries\n- 09:00-13:00: {original_description}\n"
        "- 20:00-22:00: Watch Movie\n"
        + ("    - [ ] A handwritten task.\n" if source_description == "manual_note" else "")
        + "\n"
    ).replace("\n", "\r\n").encode() + manual
    path.write_bytes(original)
    config = tmp_path / "config.json"
    log = tmp_path / "sync.log"
    config.write_text(json.dumps({
        "USE_MOCK_SOURCE": True,
        "EARLIEST_SYNC_DATE": day.isoformat(),
        "OBSIDIAN_VAULT_PATH": str(vault),
        "log": {"file_path": str(log)},
    }))

    migrated = None
    for _ in range(2):
        result = CliRunner().invoke(app, ["run", "--config", str(config)])
        content = path.read_bytes()
        if source_description not in {"multiline", "heading"}:
            assert result.exit_code == 1
            assert content == original
            assert "Ambiguous legacy time entries" in log.read_text()
            continue
        assert result.exit_code == 0, result.exception
        managed, tail = content.split(b"<!-- notes-sync:generated:end -->")
        assert b"Checklist from Toggl." in managed
        assert managed.count(b"Watch Movie") == 1 and b"Watch Movie" not in tail
        assert tail.endswith(manual)
        if migrated is not None:
            assert content == migrated
        migrated = content


@pytest.mark.parametrize("second_variant", ["divider", "tight_divider", "nested_manual", "open_fence"])
def test_cli_migrates_consecutive_legacy_toggl_dividers_and_preserves_manual_tail(
    monkeypatch, tmp_path, second_variant,
):
    from notes_sync.infrastructure.sources.toggl.mock_source import TogglMockSource

    install_services(monkeypatch)
    original_fetch = TogglMockSource._do_fetch
    first_description = "Coding Feature X\n\n***\n\nChecklist from Toggl."
    second_description = {
        "divider": "Watch Movie\n\n---\n\nReview notes from Toggl.",
        "tight_divider": "Watch Movie\n---\nReview notes from Toggl.",
        "nested_manual": "Watch Movie\n\n---\n\n- Toggl bullet",
        "open_fence": "Watch Movie\n\n---\n\n~~~text\nunclosed fence",
    }[second_variant]

    def fetch(source, start, end):
        rows = original_fetch(source, start, end)
        for row in rows:
            if row["description"] == "Coding Feature X":
                row["description"] = first_description
            elif row["description"] == "Watch Movie":
                row["description"] = second_description
        return rows

    monkeypatch.setattr(TogglMockSource, "_do_fetch", fetch)
    day = date.today()
    vault = tmp_path / "vault"
    path = ObsidianPathResolver(vault).get_diary_path(day)
    path.parent.mkdir(parents=True)
    manual = b"\r\n___\r\n\r\nManual plan.\r\n\r\n- 18:00-19:00: Family timeline.\r\n"
    extra_after_second = (
        "    - [ ] Handwritten nested task.\n" if second_variant == "nested_manual" else ""
    )
    original = (
        f"---\ndate: {day}\n---\n# Diary\n\n## 📊 Statistics\n🎯 专注(4.0h)\n\n"
        f"## Time Entries\n- 09:00-13:00: {first_description}\n"
        f"- 20:00-22:00: {second_description}\n"
        + extra_after_second
    ).replace("\n", "\r\n").encode() + manual
    path.write_bytes(original)
    config = tmp_path / "config.json"
    log = tmp_path / "sync.log"
    config.write_text(json.dumps({
        "USE_MOCK_SOURCE": True,
        "EARLIEST_SYNC_DATE": day.isoformat(),
        "OBSIDIAN_VAULT_PATH": str(vault),
        "log": {"file_path": str(log)},
    }))

    migrated = None
    for _ in range(2):
        result = CliRunner().invoke(app, ["run", "--config", str(config)])
        content = path.read_bytes()
        if second_variant in {"nested_manual", "open_fence"}:
            assert result.exit_code == 1
            assert content == original
            assert "Ambiguous legacy time entries" in log.read_text()
            continue
        assert result.exit_code == 0, result.exception
        managed, tail = content.split(b"<!-- notes-sync:generated:end -->")
        assert b"Checklist from Toggl." in managed
        assert b"Review notes from Toggl." in managed
        assert b"Checklist from Toggl." not in tail
        assert b"Review notes from Toggl." not in tail
        assert tail == b"\n" + manual
        if migrated is not None:
            assert content == migrated
        migrated = content


def test_cli_preserves_manual_timeline_before_competing_legacy_generated_headings(monkeypatch, tmp_path):
    install_services(monkeypatch)
    day = date.today()
    vault = tmp_path / "vault"
    path = ObsidianPathResolver(vault).get_diary_path(day)
    path.parent.mkdir(parents=True)
    original = (
        f"---\ndate: {day}\n---\n# Diary\n\n"
        "## Time Entries\n- 06:00-07:00: Private manual row\n\n***\n\n"
        "## 📊 Statistics\n🎯 专注(2.0h)\n\n"
        "## Time Entries\n- 21:00-23:00: Obsolete source activity\n"
    ).encode()
    path.write_bytes(original)
    config = tmp_path / "config.json"
    log = tmp_path / "sync.log"
    config.write_text(json.dumps({
        "USE_MOCK_SOURCE": True,
        "EARLIEST_SYNC_DATE": day.isoformat(),
        "OBSIDIAN_VAULT_PATH": str(vault),
        "log": {"file_path": str(log)},
    }))

    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 1
    assert path.read_bytes() == original
    assert "Ambiguous legacy time entries" in log.read_text()


@pytest.mark.parametrize(("skip_command", "skip_reason"), [
    ("run", "empty_toggl"),
    ("run", "archived"),
    ("create-diary", "existing"),
])
def test_cli_skip_paths_record_notion_step_floor_and_keep_dry_run_readonly(
    monkeypatch, tmp_path, skip_command, skip_reason,
):
    from notes_sync.config.settings import RetryConfig
    from notes_sync.infrastructure.sink.notion.pending_write import pending_path
    from notes_sync.infrastructure.sink.notion.sink import NotionSink
    from notes_sync.models.models import DiarySyncContext
    from notes_sync.models.schema import SyncAction, SyncDecision

    day = date.today()
    db_id = "8456e766-2e06-4605-ab68-72d656f261f1"
    other_db_id = "9f7bb16d-69e2-4c60-8c2d-3b1addb72e90"
    page_id = "ae49d081-12aa-4ebe-964a-30e556c01a31"
    db_key = f"notion:{db_id.replace('-', '')}:{day}"

    state = {
        "q_steps": 1000, "q_ver": "2026-01-01T00:59:00Z", "q_status": "current", "q_parent": db_id,
        "r_steps": 1000, "r_ver": "2026-01-01T00:59:00Z", "r_status": "current",
        "patches": [], "toggl_empty": False,
    }

    def build_page(steps, version, status, parent):
        return {
            "id": page_id, "object": "page", "last_edited_time": version,
            "parent": {"type": "database_id", "database_id": parent},
            "properties": {
                "Date": {"date": {"start": day.isoformat()}},
                "Steps": {"type": "number", "number": steps},
                "Status": {"type": "select", "select": {"name": status}},
                "Time Entries": {"rich_text": [{"plain_text": "existing work", "text": {"content": "existing work"}}]},
            },
        }

    real_client = httpx.Client

    def notion_handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [build_page(state["q_steps"], state["q_ver"], state["q_status"], state["q_parent"])],
                "has_more": False,
            })
        if request.method == "GET" and request.url.path == f"/v1/pages/{page_id}":
            return httpx.Response(200, json=build_page(state["r_steps"], state["r_ver"], state["r_status"], db_id))
        if request.method == "PATCH":
            props = json.loads(request.content)["properties"]
            state["patches"].append(props["Steps"]["number"])
            if len(state["patches"]) == 1:
                state["r_steps"] = props["Steps"]["number"]
                state["r_ver"] = "2026-01-01T01:00:00Z"
                return httpx.Response(503, json={
                    "code": "service_unavailable",
                    "request_id": "req-skip-guard",
                    "additional_data": {
                        "retry_guidance": [
                            "Read the object again to confirm the saved change.",
                            "Do not repeat the write.",
                        ]
                    },
                })
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"properties": {"Status": {"type": "select"}}})

    def toggl_get(url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.headers["Date"] = format_datetime(datetime.now(timezone.utc), usegmt=True)
        if url.endswith("/me"):
            data = {"id": 1, "timezone": "UTC"}
        elif url.endswith("/workspaces"):
            data = [{"id": 1}]
        else:
            data = []
        response._content = json.dumps(data).encode()
        return response

    def toggl_post(url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        if state["toggl_empty"]:
            data = []
        else:
            start = datetime.combine(day, datetime.min.time()).astimezone() + timedelta(hours=8)
            data = [{
                "user_id": 1, "description": "work", "tags": None,
                "time_entries": [{
                    "id": 1, "start": start.isoformat(),
                    "stop": (start + timedelta(hours=1)).isoformat(), "seconds": 3600,
                }],
            }]
        response._content = json.dumps(data).encode()
        return response

    def weather_get(url, *, params, **kwargs):
        if "air-quality" in url:
            payload = {"hourly": {"us_aqi": [10], "pm2_5": [1]}}
        else:
            payload = {"daily": {
                "time": [params["start_date"]], "weathercode": [0],
                "temperature_2m_max": [20], "temperature_2m_min": [10],
            }}
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "Client", lambda: real_client(transport=httpx.MockTransport(notion_handler)))
    monkeypatch.setattr(requests, "get", toggl_get)
    monkeypatch.setattr(requests, "post", toggl_post)
    monkeypatch.setattr(httpx, "get", weather_get)

    vault = tmp_path / "vault"
    steps_file = tmp_path / "steps.txt"
    config = tmp_path / "config.json"

    def write_config(steps, *, dry_run=False):
        steps_file.write_text(f"{day},{steps}\n")
        config.write_text(json.dumps({
            "NOTION_TOKEN": "tok",
            "NOTION_DATABASE_ID": db_id,
            "TOGGL_API_TOKEN": "toggl-tok",
            "OBSIDIAN_VAULT_PATH": str(vault),
            "STEPS_DATA_FILE": str(steps_file),
            "EARLIEST_SYNC_DATE": day.isoformat(),
            "DRY_RUN": dry_run,
        }))

    # Seed a confirmed PATCH pending record with step_floor=3000 at 01:00:00Z.
    NotionSink("tok", db_id, retry=RetryConfig(limit=0)).sink_data(
        day, {"Steps": 3000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
    )
    marker = pending_path(db_key)
    assert marker.exists() and state["patches"] == [3000]

    state["toggl_empty"] = skip_reason == "empty_toggl"
    state["q_status"] = "archived" if skip_reason == "archived" else "current"

    # Dry-run skip must stay strictly read-only.
    state["q_steps"], state["q_ver"], state["q_parent"] = 4500, "2026-01-01T01:02:00Z", db_id
    write_config(4000, dry_run=True)
    result = CliRunner().invoke(app, [skip_command, "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "query_step_observation" not in json.loads(marker.read_text())["response"]

    # Untrusted parent observation during a skip must be ignored.
    state["q_steps"], state["q_ver"], state["q_parent"] = 9000, "2026-01-01T01:10:00Z", other_db_id
    write_config(4000, dry_run=False)
    result = CliRunner().invoke(app, [skip_command, "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "query_step_observation" not in json.loads(marker.read_text())["response"]

    # Live skip persists the trustworthy 4500 step floor without issuing a write.
    state["q_steps"], state["q_ver"], state["q_parent"] = 4500, "2026-01-01T01:02:00Z", db_id
    write_config(4000, dry_run=False)
    result = CliRunner().invoke(app, [skip_command, "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert state["patches"] == [3000]
    assert json.loads(marker.read_text())["response"]["query_step_observation"] == {
        "step_floor": 4500,
        "last_edited_time": "2026-01-01T01:02:00+00:00",
    }

    # Stale dual reads at 3000 must stay fenced and never regress 4500 back to 4000.
    state["toggl_empty"] = False
    state["q_steps"] = state["r_steps"] = 3000
    state["q_ver"] = state["r_ver"] = "2026-01-01T01:00:00Z"
    state["q_status"] = state["r_status"] = "current"
    write_config(4000, dry_run=False)
    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 1
    assert marker.exists() and state["patches"] == [3000]

    # Once both reads catch up to 4500, a higher update clears the fence and writes 5000.
    state["q_steps"] = state["r_steps"] = 4500
    state["q_ver"] = state["r_ver"] = "2026-01-01T01:02:00Z"
    write_config(5000, dry_run=False)
    result = CliRunner().invoke(app, ["run", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert not marker.exists() and state["patches"] == [3000, 5000]
