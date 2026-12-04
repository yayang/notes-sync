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
        "description": "work",
        "tags": [],
    }
    result.update(overrides)
    return result


def response(data, status=200, headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(data).encode()
    result.headers.update(headers or {})
    return result


class TrackV9API:
    def __init__(self, monkeypatch, entries=None):
        self.entries = list(entries) if entries is not None else []
        self.clients = []
        self.projects = []
        self.calls = []
        self.entries_status = 200
        self.metadata_status = 200
        monkeypatch.setattr(requests, "get", self.get)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/me/time_entries"):
            return response(self.entries, self.entries_status)
        if url.endswith("/clients"):
            return response(self.clients, self.metadata_status)
        if url.endswith("/projects"):
            assert kwargs["params"] == {"include_archived": "true"}
            return response(self.projects, self.metadata_status)
        raise AssertionError(url)


def make_source(api_token="test_token", **kwargs):
    return TogglSource(api_token, retry=RetryConfig(limit=0, delay=0), **kwargs)


def test_toggl_source_utc_range_with_cross_day_buffer(monkeypatch):
    api = TrackV9API(monkeypatch)
    with local_timezone("Asia/Shanghai"):
        make_source().fetch_raw_data(date(2025, 12, 15), date(2025, 12, 15))
    assert len(api.calls) == 1
    _, url, kwargs = api.calls[0]
    assert url == "https://api.track.toggl.com/api/v9/me/time_entries"
    # 2025-12-15 - 2 days = 2025-12-13 00:00+08:00 -> 2025-12-12T16:00:00Z
    # 2025-12-16 00:00+08:00 -> 2025-12-15T16:00:00Z
    assert kwargs["params"] == {
        "start_date": "2025-12-12T16:00:00Z",
        "end_date": "2025-12-15T16:00:00Z",
    }
    assert kwargs["timeout"] == (5, 30)


def test_toggl_source_fetch_raw_data_uses_single_request(monkeypatch):
    api = TrackV9API(monkeypatch, [raw_entry()])
    result = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert len(result) == 1
    assert len(api.calls) == 1
    assert api.calls[0][2]["timeout"] == (5, 30)


def test_discovers_cross_day_entry_and_filters_outside_window(monkeypatch):
    api = TrackV9API(
        monkeypatch,
        [
            raw_entry(1, start="2024-12-30T10:00:00Z", stop="2024-12-30T11:00:00Z"),
            raw_entry(2, start="2024-12-31T23:00:00Z", stop="2025-01-01T07:00:00Z"),
            raw_entry(3, start="2025-01-02T00:00:00Z", stop="2025-01-02T01:00:00Z"),
        ],
    )
    data = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert [row["id"] for row in data] == [2]
    assert api.calls[0][2]["params"]["start_date"] == "2024-12-30T00:00:00Z"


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
    TrackV9API(monkeypatch, [raw_entry(), entry])

    with pytest.raises(ValueError, match=error):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_distinguishes_running_zero_and_duration_only_entries(monkeypatch):
    TrackV9API(
        monkeypatch,
        [
            raw_entry(1),
            raw_entry(2, stop=None, duration=-1),
            raw_entry(3, stop=None, duration=0),
            raw_entry(4, stop=None, duration=60),
        ],
    )

    result = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))

    assert [(entry["id"], entry["duration"]) for entry in result] == [(1, 3600), (4, 60)]


def test_invalid_time_entries_payload_fails_closed(monkeypatch):
    TrackV9API(monkeypatch)
    monkeypatch.setattr(requests, "get", lambda url, **kwargs: response({"unexpected": True}))
    with pytest.raises(ValueError, match="Invalid Toggl time entries response"):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_invalid_arguments_rejected():
    with pytest.raises(ValueError, match="cross_day_buffer_days"):
        make_source(cross_day_buffer_days=-1)
    with pytest.raises(ValueError, match="end_date"):
        make_source().fetch_raw_data(date(2025, 1, 2), date(2025, 1, 1))


def test_toggl_source_enrichment_with_str_normalization(monkeypatch):
    entries = [raw_entry(1001, project_id=101), raw_entry("entry_2", project_id="proj_102")]
    api = TrackV9API(monkeypatch, entries)
    api.clients = [{"id": 201, "name": "Work Client"}]
    api.projects = [
        {"id": "101", "name": "Project Alpha", "client_id": 201},
        {"id": "proj_102", "name": "Project Beta", "client_id": None},
    ]
    data = make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))
    assert data[0]["project_name"] == "Project Alpha"
    assert data[0]["client_name"] == "Work Client"
    assert data[1]["project_name"] == "Project Beta"
    assert len(api.calls) == 3  # time_entries + clients + projects


def test_known_project_and_client_refresh_after_cache_expiry(monkeypatch, tmp_path):
    api = TrackV9API(monkeypatch, [raw_entry(project_id=101)])
    day = date(2025, 1, 1)
    clock = Mock(return_value=10_000)
    monkeypatch.setattr("notes_sync.infrastructure.sources.toggl.source.time", clock)
    api.clients = [{"id": 201, "name": "Old client"}, {"id": 202, "name": "Other client"}]
    api.projects = [{"id": 101, "name": "💤 Sleep", "client_id": 201}]
    before = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]

    api.clients[1]["name"] = "Renamed client"
    api.projects[0].update(name="💻 Develop", client_id=202)
    clock.return_value = 10_000 + 24 * 60 * 60 - 1
    cached = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert (cached["project_name"], cached["client_name"]) == ("💤 Sleep", "Old client")
    assert cached == before
    assert len([url for _, url, _ in api.calls if url.endswith(("/clients", "/projects"))]) == 2

    clock.return_value = 10_000 + 24 * 60 * 60
    refreshed = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert (refreshed["project_name"], refreshed["client_name"]) == ("💻 Develop", "Renamed client")
    assert len([url for _, url, _ in api.calls if url.endswith(("/clients", "/projects"))]) == 4


def test_fresh_metadata_cache_cannot_cross_toggl_account(monkeypatch, tmp_path):
    api = TrackV9API(monkeypatch, [raw_entry(project_id=101)])
    day = date(2025, 1, 1)
    api.projects = [{"id": 101, "name": "Account A"}]
    make_source(api_token="token-a", cache_dir=tmp_path).fetch_raw_data(day, day)

    api.projects[0]["name"] = "Account B"
    fresh = make_source(api_token="token-b", cache_dir=tmp_path).fetch_raw_data(day, day)[0]
    assert fresh["project_name"] == "Account B"
    saved = json.loads((tmp_path / "toggl_metadata.json").read_text())
    assert "token-b" not in json.dumps(saved)


def test_new_project_id_triggers_lazy_metadata_refresh(monkeypatch, tmp_path):
    api = TrackV9API(monkeypatch, [raw_entry(1, project_id=101)])
    day = date(2025, 1, 1)
    api.projects = [{"id": 101, "name": "Existing", "client_id": None}]
    make_source(cache_dir=tmp_path).fetch_raw_data(day, day)

    api.entries = [raw_entry(2, project_id=102)]
    api.projects.append({"id": 102, "name": "New Project", "client_id": None})
    data = make_source(cache_dir=tmp_path).fetch_raw_data(day, day)
    assert data[0]["project_name"] == "New Project"


def test_legacy_cache_refreshes_only_on_first_relevant_read(monkeypatch, tmp_path):
    path = tmp_path / "toggl_metadata.json"
    legacy = {"projects": {"101": {"name": "Legacy", "client_id": None}}, "clients": {}}
    path.write_text(json.dumps(legacy))
    api = TrackV9API(monkeypatch, [raw_entry()])
    source = make_source(cache_dir=tmp_path)
    day = date(2025, 1, 1)

    source.fetch_raw_data(day, day)
    assert len(api.calls) == 1
    assert json.loads(path.read_text()) == legacy

    api.entries = [raw_entry(project_id=101)]
    api.projects = [{"id": 101, "name": "Current"}]
    assert source.fetch_raw_data(day, day)[0]["project_name"] == "Current"
    assert "account_fingerprint" in json.loads(path.read_text())


def test_failed_mandatory_refresh_neither_reuses_stale_data_nor_publishes_half_cache(
    monkeypatch, tmp_path
):
    api = TrackV9API(monkeypatch, [raw_entry(project_id=101)])
    api.projects = [{"id": 101, "name": "Project", "client_id": 201}]
    api.clients = [{"id": 201, "name": "Old client"}]
    day = date(2025, 1, 1)
    cache_dir = tmp_path / "cache"
    clock = Mock(return_value=10_000)
    monkeypatch.setattr("notes_sync.infrastructure.sources.toggl.source.time", clock)
    make_source(cache_dir=cache_dir).fetch_raw_data(day, day)
    path = cache_dir / "toggl_metadata.json"
    original = path.read_bytes()

    clock.return_value = 10_000 + 24 * 60 * 60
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


def test_metadata_failure_is_not_unknown_classification(monkeypatch):
    api = TrackV9API(monkeypatch, [raw_entry(project_id=101)])
    api.metadata_status = 503
    with pytest.raises(requests.HTTPError):
        make_source().fetch_raw_data(date(2025, 1, 1), date(2025, 1, 1))


def test_unknown_project_does_not_repeat_metadata_refresh(monkeypatch):
    api = TrackV9API(monkeypatch, [raw_entry(i, project_id=101) for i in range(20)])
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
