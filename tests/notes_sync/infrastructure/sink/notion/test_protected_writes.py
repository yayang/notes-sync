"""Exercise the public sink and history entry against a mutable HTTP boundary."""

import json
from datetime import date
from types import SimpleNamespace

import httpx
import pytest

from notes_sync.config.settings import RetryConfig
from notes_sync.infrastructure.sink.notion.sink import NotionSink
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision
from scripts import patch_notion_steps_history as history

DAY = date(2026, 1, 1)


def make_page(day=DAY, page_id="existing", status="current", steps=2000, status_type="select"):
    return {"id": page_id, "properties": {
        "Date": {"date": {"start": day.isoformat()}},
        "Name": {"title": [{"type": "text", "text": {"content": "A renamed diary"}}]},
        "Status": {"type": status_type, status_type: {"name": status}},
        "Steps": {"number": steps},
    }}


class NotionServer:
    def __init__(self, pages, status_type="select", database_id="db"):
        self.pages = pages
        self.status_type = status_type
        self.database_id = database_id
        self.writes = []
        self.queries = []
        self.requests = []

    def request(self, request):
        self.requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={
                "parent": {"type": "database_id", "database_id": self.database_id},
                "properties": {"Status": {"type": self.status_type}},
            })
        body = json.loads(request.content)
        if request.url.path.endswith("/query"):
            self.queries.append(body)
            bounds = body["filter"]["and"]
            start = bounds[0]["date"]["on_or_after"]
            end = bounds[1]["date"]["on_or_before"]
            pages = [p for p in self.pages if start <= p["properties"]["Date"]["date"]["start"] <= end]
            return httpx.Response(200, json={"results": pages, "has_more": False})
        self.writes.append((request.method, request.url.path, body))
        if request.method == "PATCH":
            target = next(p for p in self.pages if request.url.path.endswith("/" + p["id"]))
            target["properties"].update(body["properties"])
            return httpx.Response(200, json=target)
        if request.method == "POST" and request.url.path == "/v1/pages":
            target = {"id": f"created-{len(self.pages)}", "properties": body["properties"]}
            self.pages.append(target)
            return httpx.Response(200, json=target)
        pytest.fail(f"Unexpected request: {request.method} {request.url}")

    def install(self, monkeypatch):
        client = httpx.Client
        transport = httpx.MockTransport(self.request)
        monkeypatch.setattr(httpx, "Client", lambda: client(transport=transport))


@pytest.mark.parametrize("incoming", [None, 1000, 2000, 3000])
def test_sink_enforces_monotonic_steps_without_guard(monkeypatch, incoming):
    server = NotionServer([make_page()])
    server.install(monkeypatch)
    sink = NotionSink("token", "database")
    # Caller supplied an unrelated/stale identity and no Guard protection.
    sink.sink_data(DAY, {"Steps": incoming, "Status": "current", "Statistics": "new"},
                   DiarySyncContext(remote_id="wrong-page"), SyncDecision(SyncAction.UPDATE))
    props = server.pages[0]["properties"]
    assert props["Steps"]["number"] == (3000 if incoming == 3000 else 2000)
    assert all("Status" not in body["properties"] for _, _, body in server.writes)
    assert all(path.endswith("/existing") for _, path, _ in server.writes)


@pytest.mark.parametrize("status_type", ["select", "status"])
def test_sink_preserves_latest_archive_even_with_stale_current_context(monkeypatch, status_type):
    server = NotionServer([make_page(status=" ARCHIVED ", status_type=status_type)])
    server.install(monkeypatch)
    NotionSink("token", "db").sink_data(
        DAY, {"Steps": 9999, "Status": "current"},
        DiarySyncContext(remote_id="existing", status="current"), SyncDecision(SyncAction.UPDATE))
    assert server.writes == []
    assert server.pages[0]["properties"]["Steps"]["number"] == 2000


def test_sink_rejects_unrecognized_status_type_before_update(monkeypatch):
    existing = make_page(status_type="formula")
    server = NotionServer([existing])
    server.install(monkeypatch)
    with pytest.raises(ValueError, match="Status property"):
        NotionSink("t", "db").sink_data(
            DAY, {"Steps": 9999}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE)
        )
    assert server.writes == []


@pytest.mark.parametrize("status_type", ["select", "status"])
def test_blank_status_allows_update_while_preserving_target_status(monkeypatch, status_type):
    existing = make_page(status_type=status_type)
    existing["properties"]["Status"][status_type] = None
    server = NotionServer([existing])
    server.install(monkeypatch)
    NotionSink("t", "db").sink_data(
        DAY, {"Status": "current", "Steps": 3000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE)
    )
    assert len(server.writes) == 1
    assert existing["properties"]["Steps"]["number"] == 3000
    assert existing["properties"]["Status"] == {"type": status_type, status_type: None}


@pytest.mark.parametrize("status_type", ["select", "status"])
@pytest.mark.parametrize("source_id", [None, "A-B"])
def test_create_uses_configured_collection_and_status_schema(monkeypatch, status_type, source_id):
    server = NotionServer([], status_type=status_type)
    server.install(monkeypatch)
    sink = NotionSink("token", "D-B", data_source_id=source_id)

    for diary_date in (DAY, date(2026, 1, 2)):
        sink.sink_data(
            diary_date, {"Status": "current"}, DiarySyncContext(), SyncDecision(SyncAction.CREATE)
        )

    path, parent, version = (
        ("/v1/data_sources/ab", {"type": "data_source_id", "data_source_id": "ab"}, "2025-09-03")
        if source_id
        else ("/v1/databases/db", {"database_id": "db"}, "2022-06-28")
    )
    assert {request.headers["Notion-Version"] for request in server.requests} == {version}
    assert [req.url.path for req in server.requests if req.method == "GET"] == [path]
    assert [req.url.path for req in server.requests if req.url.path.endswith("/query")] == [
        f"{path}/query", f"{path}/query"
    ]
    assert len(server.writes) == 2
    for _, _, payload in server.writes:
        assert payload["parent"] == parent
        assert payload["properties"]["Status"] == {status_type: {"name": "current"}}


def test_rejects_data_source_from_another_database_before_querying(monkeypatch):
    server = NotionServer([], database_id="other")
    server.install(monkeypatch)
    with pytest.raises(ValueError, match="does not belong"):
        NotionSink("token", "db", data_source_id="data-source").sink_data(
            DAY, {"Steps": 3000}, DiarySyncContext(), SyncDecision(SyncAction.CREATE)
        )
    assert len(server.requests) == 1
    assert server.requests[0].method == "GET"


def test_create_rechecks_missing_context_and_is_idempotent(monkeypatch):
    server = NotionServer([])
    server.install(monkeypatch)
    sink = NotionSink("token", "db")
    for _ in range(2):
        sink.sink_data(DAY, {"Steps": 1000}, DiarySyncContext(), SyncDecision(SyncAction.CREATE))
    assert len(server.pages) == 1
    assert len(server.writes) == 1
    assert server.writes[0][0] == "POST"


def test_update_does_not_create_if_the_page_disappeared(monkeypatch):
    server = NotionServer([])
    server.install(monkeypatch)
    with pytest.raises(RuntimeError, match="disappeared"):
        NotionSink("t", "d").sink_data(DAY, {"Steps": 1}, DiarySyncContext(remote_id="old"), SyncDecision(SyncAction.UPDATE))
    assert server.writes == []


@pytest.mark.parametrize("action", [SyncAction.CREATE, SyncAction.UPDATE])
def test_dry_run_queries_but_never_writes(monkeypatch, action):
    server = NotionServer([] if action == SyncAction.CREATE else [make_page()])
    server.install(monkeypatch)
    NotionSink("t", "d", dry_run=True).sink_data(DAY, {"Steps": 5000}, DiarySyncContext(), SyncDecision(action))
    assert len(server.queries) == 1
    assert server.writes == []


def test_duplicate_pages_abort_before_mutation(monkeypatch):
    server = NotionServer([make_page(), make_page(page_id="duplicate")])
    server.install(monkeypatch)
    with pytest.raises(ValueError, match="Multiple"):
        NotionSink("t", "d").sink_data(DAY, {"Steps": 5000}, DiarySyncContext(), SyncDecision(SyncAction.CREATE))
    assert server.writes == []


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("source_id", [None, "data-source"])
def test_history_main_obeys_archive_monotonicity_and_preview(monkeypatch, tmp_path, apply, source_id):
    server = NotionServer([
        make_page(status="archived", status_type="status"),
        make_page(day=date(2026, 1, 2), page_id="current-low", steps=2000),
        make_page(day=date(2026, 1, 3), page_id="current-high", steps=2000),
    ], database_id="d")
    server.install(monkeypatch)
    settings = SimpleNamespace(
        NOTION_TOKEN="t", NOTION_DATABASE_ID="d", NOTION_DATA_SOURCE_ID=source_id,
        retry=RetryConfig(limit=0),
    )
    monkeypatch.setattr(history, "get_settings", lambda: settings)
    source = tmp_path / "steps.txt"
    source.write_text("2026-01-01,9000\n2026-01-02,1000\n2026-01-03,3000\n")
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source)] + (["--apply"] if apply else []))
    assert history.main() == 0
    assert [p["properties"]["Steps"]["number"] for p in server.pages] == [2000, 2000, 3000 if apply else 2000]
    assert len(server.writes) == (1 if apply else 0)
    if source_id:
        assert all(
            req.url.path == "/v1/data_sources/datasource/query"
            for req in server.requests if req.url.path.endswith("/query")
        )


def test_history_commit_rechecks_plan_state(monkeypatch):
    server = NotionServer([make_page(status="archived")])
    server.install(monkeypatch)
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="t", NOTION_DATABASE_ID="d", NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))
    history._apply_updates([(DAY, 5000, 2000, "existing")])
    assert server.writes == []


def test_utf8_large_text_avoids_ascii_expansion(monkeypatch):
    server = NotionServer([make_page()])
    server.install(monkeypatch)
    NotionSink("t", "d").sink_data(DAY, {"Time Entries": "汉" * 90_000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    assert len(server.writes) == 1
    assert len(json.dumps(server.writes[0][2], ensure_ascii=False).encode()) < 500_000


def test_total_payload_limit_rejects_before_write(monkeypatch):
    server = NotionServer([make_page()])
    server.install(monkeypatch)
    with pytest.raises(ValueError, match="500000"):
        NotionSink("t", "d").sink_data(DAY, {"Time Entries": "汉" * 170_000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    assert server.writes == []


def test_payload_cannot_move_diary_to_another_business_date(monkeypatch):
    server = NotionServer([make_page()])
    server.install(monkeypatch)
    NotionSink("t", "d").sink_data(
        DAY, {"Date": "2026-01-02", "Name": "other", "Statistics": "new"},
        DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    assert server.pages[0]["properties"]["Date"]["date"]["start"] == DAY.isoformat()
    assert "Date" not in server.writes[0][2]["properties"]
    assert "Name" not in server.writes[0][2]["properties"]


@pytest.mark.parametrize("incoming", [None, 1000, 3000])
def test_summary_uses_final_steps_even_when_guard_omits_property(monkeypatch, incoming):
    server = NotionServer([make_page()])
    server.install(monkeypatch)
    props = {"Statistics": "Focus: 2h\n🚶 步数: 1,000 steps"}
    if incoming is not None:
        props["Steps"] = incoming
    NotionSink("t", "d").sink_data(DAY, props, DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    final = server.pages[0]["properties"]
    summary = "".join(item["text"]["content"] for item in final["Statistics"]["rich_text"])
    expected = 3000 if incoming == 3000 else 2000
    assert final["Steps"]["number"] == expected
    assert summary == f"Focus: 2h\n🚶 步数: {expected:,} steps"


def test_history_steps_update_repairs_existing_generated_summary(monkeypatch):
    existing = make_page()
    existing["properties"]["Statistics"] = {"rich_text": [{"plain_text": "Focus: 2h\n🚶 步数: 2,000 steps"}]}
    server = NotionServer([existing])
    server.install(monkeypatch)
    NotionSink("t", "d").sink_data(DAY, {"Steps": 3000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    summary = "".join(item["text"]["content"] for item in existing["properties"]["Statistics"]["rich_text"])
    assert summary == "Focus: 2h\n🚶 步数: 3,000 steps"
