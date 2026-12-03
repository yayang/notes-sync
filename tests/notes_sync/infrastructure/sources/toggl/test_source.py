from contextlib import contextmanager
from datetime import date
import json
import os
import time
from unittest.mock import Mock

import pytest
import requests

from notes_sync.config.settings import RetryConfig
from notes_sync.infrastructure.sources.toggl.source import TogglSource


@contextmanager
def local_timezone(name):
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


@pytest.fixture(autouse=True)
def utc_host():
    with local_timezone("UTC"):
        yield


def raw_entry(identity=1, **overrides):
    result = {
        "id": identity,
        "start": "2025-01-01T01:00:00Z",
        "stop": "2025-01-01T02:00:00Z",
        "duration": 3600,
        "tags": [],
    }
    result.update(overrides)
    return result


def report_row(entry, user_id=42):
    return {
        "user_id": user_id,
        "description": entry.get("description"),
        "project_id": entry.get("project_id"),
        "tags": entry.get("tags", []),
        "time_entries": [{
            "id": entry["id"], "start": entry["start"],
            "stop": entry.get("stop"), "seconds": entry.get("duration"),
        }],
    }


def response(data, status=200, headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode()
    result.headers.update(headers or {})
    return result


class ReportsAPI:
    def __init__(self, monkeypatch, entries=None):
        self.entries = entries or []
        self.workspaces = [{"id": 7}]
        self.me = {"id": 42, "timezone": "UTC"}
        self.profile_date = "Wed, 01 Jan 2025 00:00:00 GMT"
        self.clients = []
        self.projects = []
        self.changes = []
        self.pages = []
        self.calls = []
        self.metadata_status = 200
        monkeypatch.setattr(requests, "get", self.get)
        monkeypatch.setattr(requests, "post", self.post)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/me"):
            headers = {"Date": self.profile_date} if self.profile_date is not None else {}
            return response(self.me, headers=headers)
        if url.endswith("/me/workspaces"):
            return response(self.workspaces)
        if url.endswith("/me/time_entries"):
            assert list(kwargs["params"]) == ["since"]
            assert isinstance(kwargs["params"]["since"], int)
            return response(self.changes)
        if url.endswith("/clients"):
            return response(self.clients, self.metadata_status)
        if url.endswith("/projects"):
            assert kwargs["params"] == {"include_archived": "true"}
            return response(self.projects, self.metadata_status)
        raise AssertionError(url)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        body = kwargs["json"]
        assert body["user_ids"] == [self.me["id"]]
        assert body["grouped"] is False
        assert body["enrich_response"] is True
        assert body["rounding"] == 0
        start, end = date.fromisoformat(body["start_date"]), date.fromisoformat(body["end_date"])
        assert 0 < (end-start).days < 365
        if self.pages:
            return self.pages.pop(0)
        return response([report_row(entry, self.me["id"]) for entry in self.entries])

    @property
    def reports(self):
        return [call for call in self.calls if call[0] == "POST"]


def make_source(**kwargs):
    return TogglSource("test_token", retry=RetryConfig(limit=0, delay=0), **kwargs)


def test_toggl_source_utc_range(monkeypatch):
    api = ReportsAPI(monkeypatch)
    with local_timezone("Asia/Shanghai"):
        make_source().fetch_raw_data(date(2025, 12, 15), date(2025, 12, 15))
    assert api.reports[0][2]["json"]["start_date"] == "2025-12-13"
    assert api.reports[0][2]["json"]["end_date"] == "2025-12-16"
    assert not any("start_date" in kwargs.get("params", {}) for method, _, kwargs in api.calls if method == "GET")


def test_toggl_source_fetch_raw_data(monkeypatch):
    api = ReportsAPI(monkeypatch, [raw_entry()])
    result = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert len(result) == 1
    assert len(api.calls) == 4  # account, workspaces, report, recent change check
    assert all(kwargs["timeout"] == (5, 30) for _, _, kwargs in api.calls)


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        (raw_entry(2, stop=None, duration=None), "missing both stop and duration"),
        (raw_entry(2, stop=None, duration=True), "finite number"),
        (raw_entry(2, stop=None, duration=float("nan")), "finite number"),
        (raw_entry(2, duration=-1), "both a stop and a running duration"),
        (raw_entry(2, stop=""), "Invalid Toggl timestamp"),
    ],
)
def test_mixed_page_with_invalid_interval_fails_closed(monkeypatch, entry, error):
    ReportsAPI(monkeypatch, [raw_entry(), entry])

    with pytest.raises(ValueError, match=error):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_reports_distinguishes_running_zero_and_duration_only_entries(monkeypatch):
    api = ReportsAPI(monkeypatch)
    duration_only = report_row(raw_entry(4, stop=None, duration=None))
    duration_only["time_entries"][0]["duration"] = 60
    api.pages = [response([
        report_row(raw_entry()),
        report_row(raw_entry(2, stop=None, duration=-1)),
        report_row(raw_entry(3, stop=None, duration=0)),
        duration_only,
    ])]

    result = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))

    assert [(entry["id"], entry["duration"]) for entry in result] == [(1, 3600), (4, 60)]


def test_reports_row_with_no_intervals_cannot_hide_a_partial_snapshot(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.pages = [response([report_row(raw_entry()), {"user_id": 42, "time_entries": []}])]

    with pytest.raises(ValueError, match="row must contain time_entries"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_toggl_source_enrichment_with_str_normalization(monkeypatch):
    entries = [raw_entry(1001, project_id=101), raw_entry("entry_2", project_id="proj_102")]
    api = ReportsAPI(monkeypatch, entries)
    api.clients = [{"id": 201, "name": "Work Client"}]
    api.projects = [
        {"id": "101", "name": "Project Alpha", "client_id": 201},
        {"id": "proj_102", "name": "Project Beta", "client_id": None},
    ]
    data = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert data[0]["project_name"] == "Project Alpha"
    assert data[0]["client_name"] == "Work Client"
    assert data[1]["project_name"] == "Project Beta"
    assert len(api.calls) == 6  # metadata refreshed once


def test_known_project_and_client_refresh_after_cache_expiry(monkeypatch, tmp_path):
    api = ReportsAPI(monkeypatch, [raw_entry(project_id=101)])
    day = date(2025, 1, 1)
    clock = Mock(return_value=10_000)
    monkeypatch.setattr("notes_sync.infrastructure.sources.toggl.source.time", clock)
    api.clients = [{"id": 201, "name": "Old client"}, {"id": 202, "name": "Other client"}]
    api.projects = [{"id": 101, "name": "💤 Sleep", "client_id": 201}]
    before = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]

    api.clients[1]["name"] = "Renamed client"
    api.projects[0].update(name="💻 Develop", client_id=202)
    clock.return_value = 13_599
    cached = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert (cached["project_name"], cached["client_name"]) == ("💤 Sleep", "Old client")
    assert cached == before
    assert len([url for _, url, _ in api.calls if url.endswith(("/clients", "/projects"))]) == 2

    clock.return_value = 13_600
    refreshed = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert (refreshed["project_name"], refreshed["client_name"]) == ("💻 Develop", "Renamed client")
    assert len([url for _, url, _ in api.calls if url.endswith(("/clients", "/projects"))]) == 4


@pytest.mark.parametrize("scope_change", ["user", "workspace"])
def test_fresh_metadata_cache_cannot_cross_toggl_scope(monkeypatch, tmp_path, scope_change):
    api = ReportsAPI(monkeypatch, [raw_entry(project_id=101)])
    day = date(2025, 1, 1)
    api.projects = [{"id": 101, "name": "Old scope"}]
    make_source(cache_dir=tmp_path).fetch_raw_data(day, day)

    if scope_change == "user":
        api.me["id"] = 43
    else:
        api.workspaces = [{"id": 8}]
    api.projects[0]["name"] = "New scope"

    fresh = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert fresh["project_name"] == "New scope"


def test_legacy_cache_refreshes_only_on_first_relevant_read(monkeypatch, tmp_path):
    path = tmp_path / "toggl_metadata.json"
    legacy = {"projects": {"101": {"name": "Legacy", "client_id": None}}, "clients": {}}
    path.write_text(json.dumps(legacy))
    api = ReportsAPI(monkeypatch, [raw_entry()])
    source = make_source(cache_dir=tmp_path)
    day = date(2025, 1, 1)

    source.fetch_raw_data(day, day)
    assert len(api.calls) == 4
    assert json.loads(path.read_text()) == legacy

    api.entries = [raw_entry(project_id=101)]
    api.projects = [{"id": 101, "name": "Current"}]
    assert source.fetch_raw_data(day, day)[0]["project_name"] == "Current"
    assert json.loads(path.read_text())["user_id"] == 42


def test_failed_mandatory_refresh_neither_reuses_stale_data_nor_publishes_half_cache(
    monkeypatch, tmp_path
):
    api = ReportsAPI(monkeypatch, [raw_entry(project_id=101)])
    api.projects = [{"id": 101, "name": "Project", "client_id": 201}]
    api.clients = [{"id": 201, "name": "Old client"}]
    day = date(2025, 1, 1)
    cache_dir = tmp_path / "cache"
    clock = Mock(return_value=10_000)
    monkeypatch.setattr("notes_sync.infrastructure.sources.toggl.source.time", clock)
    make_source(cache_dir=cache_dir).fetch_raw_data(day, day)
    path = cache_dir / "toggl_metadata.json"
    original = path.read_bytes()

    clock.return_value = 13_600
    api.clients[0]["name"] = "Refreshed client"
    original_get = api.get

    def fail_projects(url, **kwargs):
        if url.endswith("/projects"):
            return response({}, status=503)
        return original_get(url, **kwargs)

    monkeypatch.setattr(requests, "get", fail_projects)
    with pytest.raises(requests.HTTPError):
        make_source(cache_dir=cache_dir).fetch_raw_data(day, day)
    assert path.read_bytes() == original
    assert list(cache_dir.iterdir()) == [path]


def test_short_page_still_follows_all_official_cursor_headers(monkeypatch):
    api = ReportsAPI(monkeypatch)
    headers = {"X-Next-ID": "2", "X-Next-Row-Number": "2", "X-Next-Timestamp": "1735693200"}
    api.pages = [response([report_row(raw_entry(1))], headers=headers), response([report_row(raw_entry(2))])]
    result = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert {entry["id"] for entry in result} == {1, 2}
    assert api.reports[1][2]["json"]["first_id"] == 2
    assert api.reports[1][2]["json"]["first_row_number"] == 2
    assert api.reports[1][2]["json"]["first_timestamp"] == 1735693200


def test_cursors_handle_more_than_1000_entries_at_the_same_second(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.pages = [
        response([report_row(raw_entry(i)) for i in range(1000)], headers={"X-Next-ID": "1000", "X-Next-Row-Number": "1001"}),
        response([report_row(raw_entry(1000))]),
    ]
    assert len(make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))) == 1001


def test_discovers_multiday_entry_from_confirmed_history_start(monkeypatch):
    api = ReportsAPI(monkeypatch, [raw_entry(1, start="2024-12-25T23:00:00Z", stop="2025-01-01T07:00:00Z")])
    data = make_source(history_start=date(2024, 12, 1)).fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert [row["id"] for row in data] == [1]
    assert api.reports[0][2]["json"]["start_date"] == "2024-11-30"


def test_violated_history_start_fails_closed(monkeypatch):
    ReportsAPI(monkeypatch, [raw_entry(1, start="2024-12-31T23:00:00Z", stop="2025-01-01T07:00:00Z")])
    with pytest.raises(ValueError, match="confirmed history start"):
        make_source(history_start=date(2025, 1, 1)).fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_long_history_is_split_into_365_day_windows(monkeypatch):
    api = ReportsAPI(monkeypatch)
    assert make_source(history_start=date(2023, 1, 1)).fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1)) == []
    assert len(api.reports) == 3
    for previous, current in zip(api.reports, api.reports[1:]):
        assert previous[2]["json"]["end_date"] == current[2]["json"]["start_date"]


def test_all_workspaces_are_queried_for_only_the_current_user(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.workspaces = [{"id": 7}, {"id": 8}]
    make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert [url.split("/workspace/")[1].split("/")[0] for _, url, _ in api.reports] == ["7", "8"]


def test_profile_timezone_is_used_for_report_dates(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.me["timezone"] = "Etc/GMT+12"
    with local_timezone("Pacific/Kiritimati"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert api.reports[0][2]["json"]["start_date"] == "2024-12-29"
    assert api.reports[0][2]["json"]["end_date"] == "2025-01-01"


def test_page_budget_is_shared_between_workspaces(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.workspaces = [{"id": 7}, {"id": 8}]
    with pytest.raises(ValueError, match="page safety budget"):
        make_source(max_pages=1).fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert len(api.reports) == 1


def test_repeated_cursor_fails_closed(monkeypatch):
    api = ReportsAPI(monkeypatch)
    headers = {"X-Next-ID": "2"}
    api.pages = [response([report_row(raw_entry(1))], headers=headers), response([report_row(raw_entry(2))], headers=headers)]
    with pytest.raises(ValueError, match="no progress"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_changed_identity_between_pages_fails_closed(monkeypatch):
    api = ReportsAPI(monkeypatch)
    api.pages = [
        response([report_row(raw_entry())], headers={"X-Next-ID": "2"}),
        response([report_row(raw_entry(description="edited during scan"))]),
    ]
    with pytest.raises(ValueError, match="changed during"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


@pytest.mark.parametrize("changes", [[{"id": 1}], [{"id": 1, "server_deleted_at": "2025-01-01"}], [{"id": i} for i in range(1000)]])
def test_recent_change_or_deletion_aborts_before_any_sink_write(monkeypatch, changes):
    from notes_sync.core.builder import SourceProvider
    from notes_sync.core.diary_workflow import SyncDiaryWorkflow
    from notes_sync.core.guard import DefaultDiarySyncGuard
    from notes_sync.infrastructure.sources.toggl.source_trans import TogglSourceTransformer
    api = ReportsAPI(monkeypatch, [raw_entry()])
    api.changes = changes
    provider = Mock()
    workflow = SyncDiaryWorkflow(SourceProvider(make_source(history_start=date(2024, 1, 1)), TogglSourceTransformer()), [], DefaultDiarySyncGuard(), [provider])
    with pytest.raises(ValueError, match="changed during"):
        workflow._execute_sync_cycle(date(2025, 1, 1), date(2025, 1, 1))
    provider.sink.sink_data.assert_not_called()


def test_change_check_http_failure_is_not_empty_history(monkeypatch):
    api = ReportsAPI(monkeypatch)
    original = api.get
    def get(url, **kwargs):
        if url.endswith("/me/time_entries"):
            return response({}, status=503)
        return original(url, **kwargs)
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(requests.HTTPError):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_metadata_failure_is_not_unknown_classification(monkeypatch):
    api = ReportsAPI(monkeypatch, [raw_entry(project_id=101)])
    api.metadata_status = 503
    with pytest.raises(requests.HTTPError):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_unknown_project_does_not_repeat_metadata_refresh(monkeypatch):
    api = ReportsAPI(monkeypatch, [raw_entry(i, project_id=101) for i in range(20)])
    with pytest.raises(ValueError, match="unknown classification"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert len([url for _, url, _ in api.calls if url.endswith(("/projects", "/clients"))]) == 2


def test_mock_source_generates_every_requested_local_day():
    from notes_sync.infrastructure.sources.toggl.mock_source import TogglMockSource
    with local_timezone("America/Los_Angeles"):
        data = TogglMockSource().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 3))
    assert len(data) == 9
    assert {entry["start"][:10] for entry in data} == {"2025-01-01", "2025-01-02", "2025-01-03"}
    assert len({entry["id"] for entry in data}) == 9


@pytest.mark.parametrize("server_date", [None, "not a date", "Wed, 01 Jan 2025 00:00:00", "Wed, 01 Jan 2025 00:00:00 -0000"])
def test_missing_invalid_or_naive_server_date_fails_before_reports(monkeypatch, server_date):
    api = ReportsAPI(monkeypatch)
    api.profile_date = server_date
    with pytest.raises(ValueError, match="valid HTTP Date"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert api.reports == []


def test_host_clock_ahead_cannot_hide_a_change_between_report_pages(monkeypatch):
    import datetime as dt
    from types import SimpleNamespace
    import notes_sync.infrastructure.sources.toggl.source as source_module
    from notes_sync.core.builder import SourceProvider
    from notes_sync.core.diary_workflow import SyncDiaryWorkflow
    from notes_sync.core.guard import DefaultDiarySyncGuard
    from notes_sync.infrastructure.sources.toggl.source_trans import TogglSourceTransformer

    class FastHostClock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            instant = dt.datetime(2025, 1, 1, 0, 0, 10, tzinfo=dt.timezone.utc)
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    # Replace only this module's clock; leave the host and other modules untouched.
    clock = SimpleNamespace(**vars(dt))
    clock.datetime = FastHostClock
    monkeypatch.setattr(source_module, "datetime", clock)
    api = ReportsAPI(monkeypatch)
    api.pages = [
        response([report_row(raw_entry(1))], headers={"X-Next-ID": "2"}),
        response([report_row(raw_entry(2))]),
    ]
    original_get = api.get
    captured = []
    mutation_at = int(dt.datetime(2025, 1, 1, 0, 0, 1, tzinfo=dt.timezone.utc).timestamp())

    def get(url, **kwargs):
        if url.endswith("/me/time_entries"):
            assert len(api.reports) == 2
            watermark = kwargs["params"]["since"]
            captured.append(watermark)
            # A row moved or was deleted after page one on the server's clock.
            changes = [{"id": 3, "server_deleted_at": "2025-01-01T00:00:01Z"}]
            return response(changes if watermark <= mutation_at else [])
        return original_get(url, **kwargs)

    monkeypatch.setattr(requests, "get", get)
    provider = Mock()
    workflow = SyncDiaryWorkflow(
        SourceProvider(make_source(history_start=date(2024, 12, 1)), TogglSourceTransformer()),
        [], DefaultDiarySyncGuard(), [provider],
    )
    with pytest.raises(ValueError, match="changed during"):
        workflow._execute_sync_cycle(date(2025, 1, 1), date(2025, 1, 1))
    expected = int(dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc).timestamp()) - 1
    assert captured == [expected]
    provider.sink.sink_data.assert_not_called()
