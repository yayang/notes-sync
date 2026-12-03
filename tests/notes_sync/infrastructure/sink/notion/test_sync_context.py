from datetime import date, timedelta
import json
from types import SimpleNamespace

import httpx
import pytest

from notes_sync.config.settings import RetryConfig
from notes_sync.infrastructure.sink.notion.sync_context_source import NotionSyncContextSource
from notes_sync.infrastructure.sink.notion.sync_context_trans import NotionSyncContextTrans


def page(day="2026-01-01", remote_id="page", **properties):
    return {"id": remote_id, "properties": {"Date": {"date": {"start": day}}, **properties}}


def mock_http(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda: client(transport=httpx.MockTransport(handler)))


def test_notion_context_uses_date_instead_of_title():
    source = page(
        Name={"title": [{"type": "text", "text": {"content": "My renamed diary"}}]},
        Status={"select": {"name": "archived"}},
        Steps={"number": 5000},
        **{"Time Entries": {"rich_text": [{"plain_text": "09:00–10:00: Work"}]}}
    )
    context = NotionSyncContextTrans().to_context([source])[date(2026, 1, 1)]
    assert context.remote_id == "page"
    assert context.status == "archived"
    assert context.steps == 5000
    assert context.has_time_entries


@pytest.mark.parametrize("raw", [
    [{"id": "page", "properties": {}}],
    [page(day="invalid")],
    [page(), page(remote_id="other")],
    [page(Steps={"number": -1})],
    [page(Steps={"number": 1.5})],
])
def test_unusable_identity_or_steps_fails_closed(raw):
    with pytest.raises(ValueError):
        NotionSyncContextTrans().to_context(raw)


def test_reads_all_short_pages_and_limits_page_size(monkeypatch):
    bodies = []
    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if "start_cursor" not in body:
            return httpx.Response(200, json={"results": [page()], "has_more": True, "next_cursor": "next"})
        assert body["start_cursor"] == "next"
        return httpx.Response(200, json={"results": [page(day="2026-01-02", remote_id="second")], "has_more": False})
    mock_http(monkeypatch, handler)
    source = NotionSyncContextSource("token", "db", retry=RetryConfig(limit=0))
    result = source.fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1) + timedelta(days=150))
    assert len(result) == 2
    assert all(body["page_size"] <= 100 for body in bodies)


def test_repeated_cursor_aborts_instead_of_treating_result_as_complete(monkeypatch):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={"results": [], "has_more": True, "next_cursor": "same"}))
    with pytest.raises(ValueError, match="cursor"):
        NotionSyncContextSource("t", "d").fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))


@pytest.mark.parametrize("truncated_page", [1, 2])
def test_history_aborts_before_any_patch_when_notion_reports_truncation(
    monkeypatch, tmp_path, truncated_page,
):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    source.write_text("2026-01-01,3000\n2026-01-02,4000\n")
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source), "--apply"])
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="token", NOTION_DATABASE_ID="db", NOTION_DATA_SOURCE_ID="source",
        retry=RetryConfig(limit=0),
    ))
    queries = 0
    patches = []

    def handler(request):
        nonlocal queries
        if request.method == "GET":
            assert request.url.path == "/v1/data_sources/source"
            return httpx.Response(200, json={"parent": {"type": "database_id", "database_id": "db"}})
        if request.method == "PATCH":
            patches.append(request)
            return httpx.Response(200, json={})
        assert request.url.path == "/v1/data_sources/source/query"
        args = json.loads(request.content)
        queries += 1
        if queries == 2:
            assert args["start_cursor"] == "more"
        payload = {
            "results": [page(day="2026-01-01", Steps={"number": 1000})] if queries == 1 else [],
            "has_more": queries == 1,
            "next_cursor": "more" if queries == 1 else None,
        }
        if queries == truncated_page:
            payload["request_status"] = {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}
        return httpx.Response(200, json=payload)

    mock_http(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="incomplete results"):
        history.main()
    assert queries == truncated_page
    assert not patches


@pytest.mark.parametrize("status", [429, 529])
def test_query_respects_retry_after(monkeypatch, status):
    waits = []
    calls = []
    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": "60"}, json={"code": "rate_limited"})
        return httpx.Response(200, json={"results": [], "has_more": False})
    mock_http(monkeypatch, handler)
    now = [100.0]
    def advance(delay):
        waits.append(delay)
        now[0] += delay
    monkeypatch.setattr("notes_sync.infrastructure.sink.notion.sync_context_source.monotonic", lambda: now[0])
    monkeypatch.setattr("notes_sync.infrastructure.sink.notion.sync_context_source.sleep", advance)
    source = NotionSyncContextSource("t", "d", retry=RetryConfig(limit=1, delay=10))
    assert source.fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1)) == []
    assert waits == [60]
    assert len(calls) == 2


def test_permanent_read_failure_is_not_retried(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(401, json={})
    mock_http(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="401"):
        NotionSyncContextSource("t", "d").fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))
    assert len(calls) == 1


@pytest.mark.parametrize("data", [{"results": []}, {"results": [], "has_more": "false"}, {"has_more": False}])
def test_query_requires_explicit_complete_response(monkeypatch, data):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json=data))
    with pytest.raises(ValueError):
        NotionSyncContextSource("t", "d").fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))


@pytest.mark.parametrize("status", [429, 529])
def test_long_cooldown_defers_without_waiting_or_retry(monkeypatch, status):
    calls = []
    waits = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": "120"}, json={})
    mock_http(monkeypatch, handler)
    monkeypatch.setattr("notes_sync.infrastructure.sink.notion.sync_context_source.sleep", waits.append)
    with pytest.raises(RuntimeError, match="deferred"):
        NotionSyncContextSource("t", "d").fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))
    assert len(calls) == 1
    assert waits == []


def test_pagination_budget_does_not_return_partial_snapshot(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"results": [], "has_more": True, "next_cursor": str(len(calls))})
    mock_http(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="100 pages"):
        NotionSyncContextSource("t", "d").fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))
    assert len(calls) == 100


@pytest.mark.parametrize("status", [429, 529])
def test_exhausted_read_cooldown_blocks_later_dates_and_fresh_sink(monkeypatch, status):
    from notes_sync.infrastructure.sink.notion.sink import NotionSink
    from notes_sync.models.models import DiarySyncContext
    from notes_sync.models.schema import SyncAction, SyncDecision

    now = [100.0]
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": "30"}, json={})
    mock_http(monkeypatch, handler)
    monkeypatch.setattr("notes_sync.infrastructure.sink.notion.sync_context_source.monotonic", lambda: now[0])
    source = NotionSyncContextSource("t", "d", retry=RetryConfig(limit=0))
    with pytest.raises(RuntimeError, match=str(status)):
        source.fetch_raw_data(date(2026, 1, 1), date(2026, 1, 1))
    with pytest.raises(RuntimeError, match="deferred"):
        source.fetch_raw_data(date(2026, 1, 2), date(2026, 1, 2))
    with pytest.raises(RuntimeError, match="deferred"):
        NotionSink("t", "d", context_source=source).sink_data(
            date(2026, 1, 3), {"Steps": 1}, DiarySyncContext(), SyncDecision(SyncAction.CREATE))
    assert len(calls) == 1
    now[0] += 30
    with pytest.raises(RuntimeError, match=str(status)):
        source.fetch_raw_data(date(2026, 1, 2), date(2026, 1, 2))
    assert len(calls) == 2
