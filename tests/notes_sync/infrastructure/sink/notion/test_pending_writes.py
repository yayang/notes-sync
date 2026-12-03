"""A later run must not replay a write while its previous result is unknown."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from notes_sync.config.settings import RetryConfig
from notes_sync.core.locking import lock_directory
from notes_sync.infrastructure.sink.notion.pending_write import pending_path
from notes_sync.infrastructure.sink.notion.sink import NotionSink
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

DAY = date(2026, 1, 1)
KEY = "notion:db:2026-01-01"
DATABASE_ID = "8456e766-2e06-4605-ab68-72d656f261f1"
DATA_SOURCE_ID = "9f7bb16d-69e2-4c60-8c2d-3b1addb72e90"
PAGE_ID = "ae49d081-12aa-4ebe-964a-30e556c01a31"
DATABASE_KEY = f"notion:{DATABASE_ID.replace('-', '')}:{DAY}"


def page():
    return {"id": "page", "properties": {
        "Date": {"date": {"start": DAY.isoformat()}},
        "Steps": {"number": 2000},
    }}


def install(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda: client(transport=httpx.MockTransport(handler)))


def call(sink, action=SyncAction.CREATE):
    sink.sink_data(DAY, {"Steps": 3000}, DiarySyncContext(), SyncDecision(action))


@pytest.mark.parametrize("action", [SyncAction.CREATE, SyncAction.UPDATE])
@pytest.mark.parametrize("outcome", ["read_timeout", "write_timeout", "protocol", "500"])
def test_unknown_outcome_fences_new_instances_even_if_query_is_empty(monkeypatch, action, outcome):
    writes = []
    queries = []
    def handler(request):
        if request.url.path.endswith("/query"):
            queries.append(request)
            return httpx.Response(200, json={"results": [] if action == SyncAction.CREATE else [page()], "has_more": False})
        record = json.loads(pending_path(KEY).read_text())
        assert record["method"] == request.method
        assert record["payload_sha256"]
        assert "Authorization" not in record
        writes.append(request)
        if outcome == "500":
            return httpx.Response(500, json={})
        error = {"read_timeout": httpx.ReadTimeout, "write_timeout": httpx.WriteTimeout, "protocol": httpx.RemoteProtocolError}[outcome]
        raise error("result unknown", request=request)
    install(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="reconciliation") as error:
        call(NotionSink("t", "db"), action)
    assert str(pending_path(KEY)) in str(error.value)
    assert pending_path(KEY).is_file()
    # A separate run/instance must not use an empty or changed query as proof
    # that the old request has terminated.
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("t", "db"), action)
    assert len(writes) == 1
    assert len(queries) == 1


@pytest.mark.parametrize("failure", [400, 401, 403, 404, 409, 422, 429, 529, "connect", "connect_timeout"])
def test_definite_rejection_clears_fence(monkeypatch, failure):
    writes = []
    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False})
        assert pending_path(KEY).is_file()
        writes.append(request)
        if len(writes) > 1:
            return httpx.Response(200, json={"id": "created"})
        if failure == "connect":
            raise httpx.ConnectError("not connected", request=request)
        if failure == "connect_timeout":
            raise httpx.ConnectTimeout("not connected", request=request)
        return httpx.Response(failure, headers={"Retry-After": "0"}, json={})
    install(monkeypatch, handler)
    with pytest.raises(RuntimeError):
        call(NotionSink("t", "db"))
    assert not pending_path(KEY).exists()
    call(NotionSink("t", "db"))
    assert len(writes) == 2
    assert not pending_path(KEY).exists()


def test_process_interruption_leaves_fence(monkeypatch):
    writes = []
    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False})
        writes.append(request)
        raise SystemExit(7)
    install(monkeypatch, handler)
    with pytest.raises(SystemExit):
        call(NotionSink("t", "db"))
    assert pending_path(KEY).is_file()
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("t", "db"))
    assert len(writes) == 1


def test_two_independent_writers_do_not_replay_unknown_create(monkeypatch):
    first_dispatched = Event()
    release_first = Event()
    writes = []
    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False})
        writes.append(request)
        first_dispatched.set()
        assert release_first.wait(5)
        raise httpx.ReadTimeout("may still execute", request=request)
    install(monkeypatch, handler)
    def attempt():
        try:
            call(NotionSink("t", "db"))
        except RuntimeError as error:
            return str(error)
        pytest.fail("unknown write reported success")
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(attempt)
        assert first_dispatched.wait(5)
        second = executor.submit(attempt)
        release_first.set()
        assert "reconciliation" in first.result(timeout=5)
        assert "reconciliation" in second.result(timeout=5)
    assert len(writes) == 1


def test_incomplete_pending_record_still_fences_writes(monkeypatch):
    path = pending_path(KEY)
    path.parent.mkdir(parents=True)
    path.write_text("{incomplete")
    install(monkeypatch, lambda request: pytest.fail("must not contact server"))
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("t", "db"))
    assert path.read_text() == "{incomplete"


def test_dry_run_and_validation_failure_do_not_leave_marker(monkeypatch):
    writes = []
    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [page()], "has_more": False})
        writes.append(request)
        return httpx.Response(200, json={})
    install(monkeypatch, handler)
    call(NotionSink("t", "db", dry_run=True), SyncAction.UPDATE)
    assert not list((lock_directory() / "pending").glob("*.json"))
    with pytest.raises(ValueError, match="500000"):
        NotionSink("t", "db").sink_data(DAY, {"Time Entries": "汉" * 170000}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE))
    assert not list((lock_directory() / "pending").glob("*.json"))
    assert writes == []


@pytest.mark.parametrize("data_source_id", [None, DATA_SOURCE_ID])
def test_committed_create_is_verified_by_returned_page_id(monkeypatch, data_source_id):
    calls = []
    query_visible = False
    parent = (
        {"type": "data_source_id", "data_source_id": data_source_id, "database_id": DATABASE_ID}
        if data_source_id else {"type": "database_id", "database_id": DATABASE_ID}
    )
    actual_page = {**page(), "id": PAGE_ID, "object": "page", "parent": parent}

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.startswith("/v1/data_sources") and request.method == "GET":
            return httpx.Response(200, json={
                "parent": {"type": "database_id", "database_id": DATABASE_ID},
            })
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [actual_page] if query_visible else [], "has_more": False,
            })
        if request.method == "POST":
            return httpx.Response(503, json={
                "request_id": "request-one",
                "additional_data": {"committed_resource_id": PAGE_ID},
            })
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        record = json.loads(pending_path(DATABASE_KEY).read_text())
        assert record["response"] == {
            "status_code": 503, "request_id": "request-one", "committed_resource_id": PAGE_ID
        }
        return httpx.Response(200, json=actual_page)

    install(monkeypatch, handler)
    call(NotionSink("token", DATABASE_ID, data_source_id=data_source_id))
    assert calls[-1] == ("GET", f"/v1/pages/{PAGE_ID}")
    assert pending_path(DATABASE_KEY).exists()
    for _ in range(2):
        call(NotionSink("token", DATABASE_ID, data_source_id=data_source_id))
        assert pending_path(DATABASE_KEY).exists()
    query_visible = True
    call(NotionSink("token", DATABASE_ID, data_source_id=data_source_id))
    assert calls.count(("POST", "/v1/pages")) == 1
    assert not pending_path(DATABASE_KEY).exists()


@pytest.mark.parametrize("unverified", ["not_visible", "wrong_parent", "wrong_date", "wrong_id"])
def test_recovery_keeps_evidence_until_create_can_be_verified(monkeypatch, unverified):
    calls = []
    actual_page = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
    }
    ready = False

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [actual_page] if ready else [], "has_more": False,
            })
        if request.method == "POST":
            return httpx.Response(503, headers={"X-Request-Id": "request-verified"}, json={
                "request_id": "invalid request id with spaces",
                "additional_data": {
                    "committed_resource_id": PAGE_ID,
                    "private": "unexpected response detail",
                },
            })
        if ready:
            return httpx.Response(200, json=actual_page)
        if unverified == "not_visible":
            return httpx.Response(404, json={})
        if unverified == "wrong_parent":
            return httpx.Response(200, json={
                **actual_page, "parent": {"type": "database_id", "database_id": DATA_SOURCE_ID},
            })
        if unverified == "wrong_date":
            props = {"Date": {"date": {"start": "2026-01-02"}}}
            return httpx.Response(200, json={**actual_page, "properties": props})
        return httpx.Response(200, json={**actual_page, "id": DATA_SOURCE_ID})

    install(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("token", DATABASE_ID))

    marker = pending_path(DATABASE_KEY)
    evidence = json.loads(marker.read_text())["response"]
    assert evidence == {
        "status_code": 503, "committed_resource_id": PAGE_ID, "request_id": "request-verified"
    }
    ready = True
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("token", DATABASE_ID, dry_run=True))
    assert marker.exists()

    call(NotionSink("token", DATABASE_ID))
    assert calls.count(("POST", "/v1/pages")) == 1
    assert calls.count(("GET", f"/v1/pages/{PAGE_ID}")) == 2
    assert not marker.exists()


def test_unknown_legacy_marker_blocks_modern_write_without_dispatch(monkeypatch):
    marker = pending_path(DATABASE_KEY)
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({
        "version": 1, "method": "POST", "url": "https://api.notion.com/v1/pages",
        "target": DATABASE_KEY,
    }))
    install(monkeypatch, lambda request: pytest.fail("unknown write must remain fenced"))
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("token", DATABASE_ID, data_source_id=DATA_SOURCE_ID))
    assert marker.exists()


def test_503_without_valid_page_id_keeps_only_safe_tracking_evidence(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [], "has_more": False})
        assert request.method == "POST"
        return httpx.Response(503, json={
            "request_id": "r" * 129,
            "additional_data": {"committed_resource_id": "../other-page"},
        })

    install(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="reconciliation"):
        call(NotionSink("token", DATABASE_ID))
    assert json.loads(pending_path(DATABASE_KEY).read_text())["response"] == {"status_code": 503}


def saved_patch_response():
    return httpx.Response(503, json={
        "code": "service_unavailable",
        "request_id": "patch-request",
        "additional_data": {
            "retry_guidance": [
                "Read the object again to confirm the saved change.",
                "Do not repeat the write.",
            ],
            "private": "unrecognized response detail",
        },
    })


@pytest.mark.parametrize(("defer_confirmation", "remote_edit"), [
    (False, False), (True, False), (False, True),
])
def test_history_verifies_saved_patch_and_later_update_can_proceed(
    monkeypatch, tmp_path, defer_confirmation, remote_edit,
):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    source.write_text(f"{DAY},3000\n")
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source), "--apply"])
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="private-token", NOTION_DATABASE_ID=DATABASE_ID, NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))
    actual = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "last_edited_time": "2026-01-01T00:59:00Z",
    }
    actual["properties"]["Steps"]["number"] = 1000
    patches = []
    confirmations = []

    def handler(request):
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [actual], "has_more": False})
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            assert request.extensions["timeout"]["read"] == 5.0
            marker = pending_path(DATABASE_KEY).read_text()
            confirmations.append(json.loads(marker)["response"])
            assert "private-token" not in marker
            assert "unrecognized response detail" not in marker
            if defer_confirmation and len(confirmations) == 1:
                return httpx.Response(503, json={})
            return httpx.Response(200, json=actual)
        assert request.method == "PATCH"
        assert request.extensions["timeout"] == {
            "connect": 5.0, "read": 65.0, "write": 5.0, "pool": 5.0,
        }
        props = json.loads(request.content)["properties"]
        patches.append(props["Steps"]["number"])
        actual["properties"].update(props)
        if len(patches) == 1:
            actual["last_edited_time"] = "2026-01-01T09:00:00+08:00"
            return saved_patch_response()
        return httpx.Response(200, json=actual)

    install(monkeypatch, handler)
    if defer_confirmation:
        with pytest.raises(RuntimeError, match="reconciliation"):
            history.main()
    else:
        assert history.main() == 0
    marker = pending_path(DATABASE_KEY)
    response = json.loads(marker.read_text())["response"]
    if defer_confirmation:
        assert "patch_confirmation" not in response
    else:
        assert response["patch_confirmation"] == {
            "sha256": response["patch_expectation"]["sha256"],
            "last_edited_time": "2026-01-01T01:00:00+00:00",
            "step_floor": 3000,
        }
    assert patches == [3000]
    if remote_edit:
        actual["properties"]["Steps"]["number"] = 3500
        actual["last_edited_time"] = "2026-01-01T01:01:00Z"
    source.write_text(f"{DAY},4000\n")
    assert history.main() == 0
    assert patches == [3000, 4000]
    assert len(confirmations) == 2
    assert confirmations[0]["patch_saved"] is True
    assert confirmations[0]["request_id"] == "patch-request"
    expectation = confirmations[0]["patch_expectation"]
    assert set(expectation) == {"properties", "includes_icon", "sha256"}
    assert expectation["properties"] == {"Steps": "number"}
    assert expectation["includes_icon"] is False and len(expectation["sha256"]) == 64
    assert not pending_path(DATABASE_KEY).exists()


@pytest.mark.parametrize("disagreement", [
    "stale_plain", "missing_query", "formatted_current", "formatted_saved_statistics",
])
def test_history_waits_for_latest_statistics_before_increasing_steps(
    monkeypatch, tmp_path, disagreement,
):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    source.write_text(f"{DAY},3000\n")
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source), "--apply"])
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="token", NOTION_DATABASE_ID=DATABASE_ID, NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))
    actual = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "last_edited_time": "2026-01-01T00:59:00Z",
    }
    saved_statistics = disagreement == "formatted_saved_statistics"
    formatted_current = disagreement in ("formatted_current", "formatted_saved_statistics")
    original_steps = "1,000" if saved_statistics else "3,000"
    original = {"rich_text": [{"text": {"content": f"旧手记\n🚶 步数: {original_steps} steps"}}]}
    actual["properties"].update(Steps={"number": 1000}, Statistics=original)
    patches = []
    stale_query = False

    def handler(request):
        if request.url.path.endswith("/query"):
            queried = {**actual, "properties": dict(actual["properties"])}
            if stale_query:
                if disagreement == "missing_query":
                    queried["properties"].pop("Statistics")
                elif saved_statistics:
                    # Both reads claim the same version, steps and content. Only the
                    # formatting disagrees, so the confirmed write must stay fenced.
                    fragments = actual["properties"]["Statistics"]["rich_text"]
                    queried["properties"]["Statistics"] = {"rich_text": [
                        {**fragment, "annotations": {"italic": True}} for fragment in fragments
                    ]}
                else:
                    queried["properties"]["Statistics"] = original
            return httpx.Response(200, json={"results": [queried], "has_more": False})
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            return httpx.Response(200, json=actual)
        assert request.method == "PATCH"
        props = json.loads(request.content)["properties"]
        patches.append(props)
        actual["properties"].update(props)
        if len(patches) == 1:
            actual["last_edited_time"] = "2026-01-01T01:00:00Z"
            return saved_patch_response()
        return httpx.Response(200, json=actual)

    install(monkeypatch, handler)
    assert history.main() == 0
    expected = {"Steps": {"number": 3000}}
    if saved_statistics:
        expected["Statistics"] = {"rich_text": [{"text": {"content": "旧手记\n🚶 步数: 3,000 steps"}}]}
    assert patches == [expected]
    marker = pending_path(DATABASE_KEY)
    assert marker.exists()

    newest_steps = 3000 if saved_statistics else 3500
    newest_note = "旧手记" if saved_statistics else "新版手记"
    new_fragment = {"type": "text", "text": {"content": f"{newest_note}\n🚶 步数: {newest_steps:,} steps"}}
    if formatted_current:
        new_fragment["annotations"] = {"bold": True}
    newest = {"rich_text": [new_fragment]}
    actual["properties"].update(Steps={"number": newest_steps}, Statistics=newest)
    source.write_text(f"{DAY},4000\n")
    if saved_statistics:
        with pytest.raises(RuntimeError, match="reconciliation"):
            history.main()
        assert marker.exists() and patches == [expected]

    actual["last_edited_time"] = "2026-01-01T01:01:00Z"
    stale_query = True
    message = "date query has not confirmed" if saved_statistics else "Statistics disagree"
    with pytest.raises(RuntimeError, match=message):
        history.main()
    assert marker.exists()
    assert len(patches) == 1
    assert actual["properties"]["Statistics"] == newest
    if saved_statistics:
        pending = json.loads(marker.read_text())
        proof = pending["response"]["patch_confirmation"]
        assert proof["observed_sha256"] != proof["sha256"]
        assert "旧手记" not in json.dumps(pending, ensure_ascii=False)

    stale_query = False
    assert history.main() == 0
    assert len(patches) == 2 and patches[1]["Steps"] == {"number": 4000}
    assert not marker.exists()
    if formatted_current:
        assert "Statistics" not in patches[1]
        assert actual["properties"]["Statistics"] == newest
    else:
        assert actual["properties"]["Statistics"]["rich_text"] == [
            {"text": {"content": "新版手记\n🚶 步数: 4,000 steps"}},
        ]


@pytest.mark.parametrize(("name", "replacement"), [
    ("Focus Hours", {"type": "number", "number": None}),
    ("Weather", {"type": "select", "select": None}),
    ("icon", None),
    ("icon", {"type": "emoji", "emoji": "🌙"}),
    ("icon", {"type": "custom_emoji", "custom_emoji": {"id": DATA_SOURCE_ID}}),
    ("icon", {"type": "icon", "icon": {"name": "moon", "color": "blue"}}),
])
def test_history_accepts_newer_native_values_from_both_reads(monkeypatch, tmp_path, name, replacement):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    source.write_text(f"{DAY},4000\n")
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source), "--apply"])
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="token", NOTION_DATABASE_ID=DATABASE_ID, NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))
    actual = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
        "last_edited_time": "2026-01-01T00:59:00Z",
    }
    patches = []
    query_omits_edit = False

    def handler(request):
        if request.url.path.endswith("/query"):
            queried = {**actual, "properties": dict(actual["properties"])}
            if query_omits_edit:
                (queried if name == "icon" else queried["properties"]).pop(name)
            return httpx.Response(200, json={"results": [queried], "has_more": False})
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            return httpx.Response(200, json=actual)
        assert request.method == "PATCH"
        patch = json.loads(request.content)
        patches.append(patch)
        actual["properties"].update(patch["properties"])
        if "icon" in patch:
            actual["icon"] = patch["icon"]
        if len(patches) == 1:
            actual["last_edited_time"] = "2026-01-01T01:00:00Z"
            return saved_patch_response()
        return httpx.Response(200, json=actual)

    install(monkeypatch, handler)
    NotionSink("token", DATABASE_ID, retry=RetryConfig(limit=0)).sink_data(
        DAY, {"Steps": 3000, "Focus Hours": 2, "Weather": "Sunny", "Icon": "https://example.invalid/icon"},
        DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
    )
    marker = pending_path(DATABASE_KEY)
    response = json.loads(marker.read_text())["response"]
    assert response["patch_confirmation"]["sha256"] == response["patch_expectation"]["sha256"]
    assert response["patch_confirmation"]["step_floor"] == 3000

    edited = actual if name == "icon" else actual["properties"]
    edited[name] = replacement
    actual["last_edited_time"] = "2026-01-01T01:01:00Z"
    actual["properties"]["Steps"]["number"] = None
    with pytest.raises(RuntimeError, match="reconciliation"):
        history.main()
    assert marker.exists() and len(patches) == 1

    actual["properties"]["Steps"]["number"] = 3000
    query_omits_edit = True
    with pytest.raises(RuntimeError, match="date query has not confirmed"):
        history.main()
    assert marker.exists() and len(patches) == 1

    query_omits_edit = False
    assert history.main() == 0
    assert len(patches) == 2 and patches[-1] == {"properties": {"Steps": {"number": 4000}}}
    assert edited[name] == replacement
    assert not marker.exists()


@pytest.mark.parametrize("case", [
    "no_initial_proof",
    "no_initial_version",
    "naive_version",
    "edited_at_initial_version",
    "older_retrieval",
    "older_query",
    "different_projection",
    "below_step_floor",
    "archived_disagreement",
    "timeline_disagreement",
    "duplicate_query",
    "confirmation_write_failure",
])
def test_suspected_supersession_stays_fenced_without_matching_newer_reads(
    monkeypatch, case,
):
    import notes_sync.infrastructure.sink.notion.sink as sink_module

    identity = {
        "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
    }
    remote_steps = 1000
    remote_version = "2026-01-01T00:59:00Z"
    after_remote_edit = False
    patches = []

    def build_page(steps, version):
        record = {**page(), **identity, "last_edited_time": version}
        record["properties"]["Steps"]["number"] = steps
        return record

    def handler(request):
        nonlocal remote_steps, remote_version
        if request.url.path.endswith("/query"):
            query = build_page(remote_steps, remote_version)
            if after_remote_edit and case == "older_query":
                query["last_edited_time"] = "2026-01-01T01:00:00Z"
            if after_remote_edit and case == "different_projection":
                query["properties"]["Steps"]["number"] = 3600
            rows = [query]
            if after_remote_edit and case == "duplicate_query":
                rows.append({**query, "id": DATA_SOURCE_ID})
            return httpx.Response(200, json={"results": rows, "has_more": False})
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            if not after_remote_edit and case == "no_initial_proof":
                return httpx.Response(404, json={})
            retrieved = build_page(remote_steps, remote_version)
            if after_remote_edit and case == "older_retrieval":
                retrieved["last_edited_time"] = "2026-01-01T00:59:00Z"
            if after_remote_edit and case == "archived_disagreement":
                retrieved["properties"]["Status"] = {"select": {"name": "archived"}}
            if after_remote_edit and case == "timeline_disagreement":
                retrieved["properties"]["Time Entries"] = {"rich_text": [{"plain_text": "entry"}]}
            return httpx.Response(200, json=retrieved)
        assert request.method == "PATCH"
        remote_steps = json.loads(request.content)["properties"]["Steps"]["number"]
        remote_version = None if case == "no_initial_version" else "2026-01-01T01:00:00Z"
        patches.append(remote_steps)
        return saved_patch_response()

    if case == "confirmation_write_failure":
        record_pending_response = sink_module.record_pending_response

        def fail_recording_confirmation(path, evidence):
            if "patch_confirmation" in evidence:
                raise OSError("simulated local persistence failure")
            return record_pending_response(path, evidence)

        monkeypatch.setattr(sink_module, "record_pending_response", fail_recording_confirmation)

    def update(steps):
        NotionSink("token", DATABASE_ID, retry=RetryConfig(limit=0)).sink_data(
            DAY, {"Steps": steps}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
        )

    install(monkeypatch, handler)
    if case in ("no_initial_proof", "confirmation_write_failure"):
        with pytest.raises(RuntimeError, match="reconciliation|Cannot save"):
            update(3000)
        marker_record = json.loads(pending_path(DATABASE_KEY).read_text())
        assert "patch_confirmation" not in marker_record["response"]
    else:
        update(3000)
    after_remote_edit = True
    remote_steps = 2500 if case == "below_step_floor" else 3500
    remote_version = {
        "edited_at_initial_version": "2026-01-01T09:00:00+08:00",
        "naive_version": "2026-01-01T01:01:00",
    }.get(case, "2026-01-01T01:01:00Z")

    with pytest.raises((RuntimeError, ValueError), match="reconciliation|Multiple Notion pages"):
        update(4000)
    assert patches == [3000]
    assert pending_path(DATABASE_KEY).exists()


def test_lagging_query_does_not_discard_a_newer_verified_retrieval(monkeypatch):
    retrieval_steps, query_steps = 1000, 1000
    retrieval_version = query_version = "2026-01-01T00:59:00Z"
    patches = []

    def remote(steps, version):
        result = {
            **page(), "id": PAGE_ID, "object": "page", "last_edited_time": version,
            "parent": {"type": "database_id", "database_id": DATABASE_ID},
        }
        result["properties"]["Steps"]["number"] = steps
        return result

    def handler(request):
        nonlocal retrieval_steps, retrieval_version
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [remote(query_steps, query_version)], "has_more": False,
            })
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            return httpx.Response(200, json=remote(retrieval_steps, retrieval_version))
        assert request.method == "PATCH"
        retrieval_steps = json.loads(request.content)["properties"]["Steps"]["number"]
        patches.append(retrieval_steps)
        retrieval_version = "2026-01-01T01:00:00Z"
        return saved_patch_response() if len(patches) == 1 else httpx.Response(200, json={})

    def update(steps):
        NotionSink("token", DATABASE_ID, retry=RetryConfig(limit=0)).sink_data(
            DAY, {"Steps": steps}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
        )

    install(monkeypatch, handler)
    update(3000)
    retrieval_steps, retrieval_version = 4500, "2026-01-01T01:02:00Z"
    query_steps, query_version = 3500, "2026-01-01T01:01:00Z"
    with pytest.raises(RuntimeError, match="Notion date query has not confirmed"):
        update(4000)
    marker = pending_path(DATABASE_KEY)
    proof = json.loads(marker.read_text())["response"]["patch_confirmation"]
    assert proof["last_edited_time"] == "2026-01-01T01:02:00+00:00"
    assert proof["step_floor"] == 4500
    assert proof["observed_sha256"] != proof["sha256"]

    retrieval_steps, retrieval_version = query_steps, query_version
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(4000)
    assert marker.exists()
    assert patches == [3000]

    retrieval_steps = query_steps = 4500
    retrieval_version, query_version = "2026-01-01T01:02:00Z", "2026-01-01T09:02:00+08:00"
    update(5000)
    assert patches == [3000, 5000]
    assert not marker.exists()


@pytest.mark.parametrize("query_edit_time", ["2026-01-01T01:00:00Z", "2026-01-01T01:01:00Z"])
def test_history_keeps_query_step_floor_when_page_retrieval_lags(monkeypatch, tmp_path, query_edit_time):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    monkeypatch.setattr("sys.argv", ["patch_notion_steps_history.py", str(source), "--apply"])
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="token", NOTION_DATABASE_ID=DATABASE_ID, NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))

    initial_version = "2026-01-01T00:59:00Z"
    confirmed_version = "2026-01-01T01:00:00Z"
    retrieval_steps = query_steps = 1000
    retrieval_version = query_version = initial_version
    query_parent = DATABASE_ID
    patches = []

    def remote(steps, version, parent):
        result = {
            **page(), "id": PAGE_ID, "object": "page", "last_edited_time": version,
            "parent": {"type": "database_id", "database_id": parent},
        }
        result["properties"]["Steps"]["number"] = steps
        return result

    def handler(request):
        nonlocal retrieval_steps, retrieval_version
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [remote(query_steps, query_version, query_parent)], "has_more": False,
            })
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            return httpx.Response(200, json=remote(retrieval_steps, retrieval_version, DATABASE_ID))
        assert request.method == "PATCH"
        retrieval_steps = json.loads(request.content)["properties"]["Steps"]["number"]
        patches.append(retrieval_steps)
        retrieval_version = confirmed_version
        return saved_patch_response() if len(patches) == 1 else httpx.Response(200, json={})

    def update(steps):
        source.write_text(f"{DAY},{steps}\n")
        return history.main()

    install(monkeypatch, handler)
    assert update(3000) == 0
    marker = pending_path(DATABASE_KEY)
    query_steps, query_version, query_parent = 9000, "2026-01-01T01:10:00Z", DATA_SOURCE_ID
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(10_000)
    assert "query_step_observation" not in json.loads(marker.read_text())["response"]

    query_steps, query_version, query_parent = 3500, query_edit_time, DATABASE_ID
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(5000)
    response = json.loads(marker.read_text())["response"]
    assert response["patch_confirmation"]["step_floor"] == 3000
    assert response["query_step_observation"]["step_floor"] == 3500

    query_steps, query_version = 3000, confirmed_version
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(3250)
    assert marker.exists() and patches == [3000]

    retrieval_steps, retrieval_version = 3500, "2026-01-01T01:02:00Z"
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(5000)
    # The exact retrieval now regresses behind its recorded proof, but the query sees 4500.
    retrieval_steps, retrieval_version = 3000, confirmed_version
    query_steps, query_version = 4500, "2026-01-01T01:03:00Z"
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(5000)
    proof = json.loads(marker.read_text())["response"]
    assert proof["patch_confirmation"]["step_floor"] == 3500
    assert proof["query_step_observation"]["step_floor"] == 4500

    query_steps = retrieval_steps = 3500
    query_version = retrieval_version = "2026-01-01T01:02:00Z"
    with pytest.raises(RuntimeError, match="reconciliation"):
        update(4000)
    assert marker.exists() and patches == [3000]
    query_steps = retrieval_steps = 4500
    query_version = retrieval_version = "2026-01-01T01:03:00Z"
    assert update(5000) == 0
    assert patches == [3000, 5000] and not marker.exists()


def test_history_early_skip_records_step_floor_and_keeps_preview_readonly(monkeypatch, tmp_path):
    from scripts import patch_notion_steps_history as history

    source = tmp_path / "steps.txt"
    monkeypatch.setattr(history, "get_settings", lambda: SimpleNamespace(
        NOTION_TOKEN="token", NOTION_DATABASE_ID=DATABASE_ID, NOTION_DATA_SOURCE_ID=None,
        retry=RetryConfig(limit=0),
    ))

    initial_version = "2026-01-01T00:59:00Z"
    confirmed_version = "2026-01-01T01:00:00Z"
    retrieval_steps = query_steps = 1000
    retrieval_version = query_version = initial_version
    query_parent = DATABASE_ID
    patches = []

    def remote(steps, version, parent):
        result = {
            **page(), "id": PAGE_ID, "object": "page", "last_edited_time": version,
            "parent": {"type": "database_id", "database_id": parent},
        }
        result["properties"]["Steps"]["number"] = steps
        return result

    def handler(request):
        nonlocal retrieval_steps, retrieval_version
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={
                "results": [remote(query_steps, query_version, query_parent)], "has_more": False,
            })
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            return httpx.Response(200, json=remote(retrieval_steps, retrieval_version, DATABASE_ID))
        assert request.method == "PATCH"
        retrieval_steps = json.loads(request.content)["properties"]["Steps"]["number"]
        patches.append(retrieval_steps)
        retrieval_version = confirmed_version
        return saved_patch_response() if len(patches) == 1 else httpx.Response(200, json={})

    def run_history(steps, *, apply=True):
        source.write_text(f"{DAY},{steps}\n")
        argv = ["patch_notion_steps_history.py", str(source)]
        if apply:
            argv.append("--apply")
        monkeypatch.setattr("sys.argv", argv)
        return history.main()

    install(monkeypatch, handler)
    assert run_history(3000, apply=True) == 0
    marker = pending_path(DATABASE_KEY)
    assert marker.exists() and patches == [3000]

    # Preview mode must stay read-only even when it observes a higher step count.
    query_steps, query_version, query_parent = 4500, "2026-01-01T01:02:00Z", DATABASE_ID
    assert run_history(4000, apply=False) == 0
    assert "query_step_observation" not in json.loads(marker.read_text())["response"]

    # An untrusted parent observation during an early skip must not pollute the fence.
    query_steps, query_version, query_parent = 9000, "2026-01-01T01:10:00Z", DATA_SOURCE_ID
    assert run_history(4000, apply=True) == 0
    assert "query_step_observation" not in json.loads(marker.read_text())["response"]

    # Execution mode skipping on target <= existing must persist the trustworthy higher bound.
    query_steps, query_version, query_parent = 4500, "2026-01-01T01:02:00Z", DATABASE_ID
    assert run_history(4000, apply=True) == 0
    assert patches == [3000]
    observation = json.loads(marker.read_text())["response"]["query_step_observation"]
    assert observation == {
        "step_floor": 4500,
        "last_edited_time": "2026-01-01T01:02:00+00:00",
    }

    # Subsequent stale reads from both paths must not regress 4500 back to 4000.
    retrieval_steps = query_steps = 3000
    retrieval_version = query_version = confirmed_version
    with pytest.raises(RuntimeError, match="reconciliation"):
        run_history(4000, apply=True)
    assert marker.exists() and patches == [3000]

    # Once both reads reflect the observed bound, a higher update clears the fence and writes.
    retrieval_steps = query_steps = 4500
    retrieval_version = query_version = "2026-01-01T01:02:00Z"
    assert run_history(5000, apply=True) == 0
    assert patches == [3000, 5000] and not marker.exists()


@pytest.mark.parametrize("conflict", [
    "guidance", "steps", "date", "page", "data_source", "rich_text", "icon",
])
def test_saved_patch_with_ambiguous_evidence_stays_fenced(monkeypatch, conflict):
    actual = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "data_source_id", "data_source_id": DATA_SOURCE_ID, "database_id": DATABASE_ID},
    }
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.startswith("/v1/data_sources/"):
            return httpx.Response(200, json={"parent": {"type": "database_id", "database_id": DATABASE_ID}})
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"results": [actual], "has_more": False})
        if request.method == "PATCH":
            body = json.loads(request.content)
            actual["properties"].update(body["properties"])
            actual["icon"] = body["icon"]
            if conflict == "guidance":
                return httpx.Response(503, json={
                    "code": "service_unavailable",
                    "additional_data": {"retry_guidance": ["Do not repeat the write."]},
                })
            return saved_patch_response()
        assert request.method == "GET" and request.url.path == f"/v1/pages/{PAGE_ID}"
        check = json.loads(json.dumps(actual))
        if conflict == "steps":
            check["properties"]["Steps"]["number"] = 2000
        elif conflict == "date":
            check["properties"]["Date"]["date"]["start"] = "2026-01-02"
        elif conflict == "page":
            check["id"] = DATABASE_ID
        elif conflict == "data_source":
            check["parent"]["data_source_id"] = DATABASE_ID
        elif conflict == "rich_text":
            check["properties"]["Time Entries"]["rich_text"][0]["annotations"] = {"bold": True}
        elif conflict == "icon":
            check["icon"]["external"]["url"] = "https://example.invalid/changed"
        return httpx.Response(200, json=check)

    install(monkeypatch, handler)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="reconciliation"):
            NotionSink("token", DATABASE_ID, data_source_id=DATA_SOURCE_ID).sink_data(
                DAY, {"Steps": 3000, "Time Entries": "new activity", "Icon": "https://example.invalid/icon"},
                DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
            )
    assert calls.count(("PATCH", f"/v1/pages/{PAGE_ID}")) == 1
    assert calls.count(("GET", f"/v1/pages/{PAGE_ID}")) == (0 if conflict == "guidance" else 2)
    assert pending_path(DATABASE_KEY).exists()


def test_recovered_patch_matches_notion_read_values_without_repeating_write(monkeypatch):
    actual = {
        **page(), "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
    }
    requests = []
    read_available = False
    query_caught_up = False
    data = {
        "Time Entries": "activity with a long description",
        "Focus Hours": 1.0, "Weather": "Sunny",
        "Icon": "https://example.invalid/icon",
    }

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path.endswith("/query"):
            if not query_caught_up and requests.count(("PATCH", f"/v1/pages/{PAGE_ID}")):
                # The query can stay stale even after retrieval sees the saved PATCH.
                return httpx.Response(200, json={
                    "results": [{**page(), "id": PAGE_ID}], "has_more": False,
                })
            return httpx.Response(200, json={"results": [actual], "has_more": False})
        if request.method == "PATCH":
            body = json.loads(request.content)
            actual["properties"].update(body["properties"])
            actual["icon"] = body["icon"]
            actual["properties"]["Focus Hours"] = {"type": "number", "number": 1}
            actual["properties"]["Weather"]["select"]["id"] = "server-added-id"
            actual["properties"]["Time Entries"]["rich_text"] = [
                {"type": "text", "text": {"content": part, "link": None},
                 "plain_text": part, "annotations": {"bold": False, "color": "default"}, "href": None}
                for part in ("activity with ", "a long description")
            ]
            return saved_patch_response()
        assert request.method == "GET" and request.url.path == f"/v1/pages/{PAGE_ID}"
        return httpx.Response(200, json=actual) if read_available else httpx.Response(404, json={})

    def update():
        NotionSink("token", DATABASE_ID).sink_data(
            DAY, data, DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
        )

    install(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="reconciliation"):
        update()
    read_available = True
    with pytest.raises(RuntimeError, match="Notion date query has not confirmed"):
        update()
    assert pending_path(DATABASE_KEY).exists()
    query_caught_up = True
    update()
    assert requests.count(("PATCH", f"/v1/pages/{PAGE_ID}")) == 1
    assert requests.count(("GET", f"/v1/pages/{PAGE_ID}")) == 3
    assert not pending_path(DATABASE_KEY).exists()


@pytest.mark.parametrize(("next_steps", "read_case", "expected_patches"), [
    (2000, None, [3000]),
    (3000, None, [3000]),
    (4000, None, [3000, 4000]),
    (4000, "archived_in_query", [3000]),
    (4000, "archived_in_retrieval", [3000]),
    (4000, "different_page_in_query", [3000]),
])
@pytest.mark.parametrize("defer_confirmation", [False, True])
def test_patch_recovery_rejects_stale_steps_and_preserves_archive(
    monkeypatch, next_steps, read_case, expected_patches, defer_confirmation,
):
    identity = {
        "id": PAGE_ID, "object": "page",
        "parent": {"type": "database_id", "database_id": DATABASE_ID},
    }
    patches = []
    read_available = not defer_confirmation
    query_steps = 1000
    query_archived = False

    def handler(request):
        if request.url.path.endswith("/query"):
            queried = {**page(), **identity}
            queried["properties"]["Steps"]["number"] = query_steps
            if query_archived:
                queried["properties"]["Status"] = {"select": {"name": "archived"}}
            if patches and read_case == "different_page_in_query":
                queried["id"] = DATA_SOURCE_ID
            return httpx.Response(200, json={"results": [queried], "has_more": False})
        assert request.url.path == f"/v1/pages/{PAGE_ID}"
        if request.method == "GET":
            if not read_available:
                return httpx.Response(404, json={})
            confirmed = {**page(), **identity}
            confirmed["properties"]["Steps"]["number"] = 3000
            if read_case == "archived_in_retrieval":
                confirmed["properties"]["Status"] = {"select": {"name": "archived"}}
            return httpx.Response(200, json=confirmed)
        assert request.method == "PATCH"
        patches.append(json.loads(request.content)["properties"]["Steps"]["number"])
        return saved_patch_response() if len(patches) == 1 else httpx.Response(200, json={})

    def update(steps):
        NotionSink("token", DATABASE_ID).sink_data(
            DAY, {"Steps": steps}, DiarySyncContext(), SyncDecision(SyncAction.UPDATE),
        )

    install(monkeypatch, handler)
    if defer_confirmation:
        with pytest.raises(RuntimeError, match="reconciliation"):
            update(3000)
    else:
        update(3000)
    assert pending_path(DATABASE_KEY).exists()
    read_available = True
    for _ in range(2):
        with pytest.raises(RuntimeError, match="Notion date query has not confirmed"):
            update(next_steps)
        assert pending_path(DATABASE_KEY).exists()
        assert patches == [3000]

    query_steps = 3000
    if read_case == "archived_in_retrieval":
        with pytest.raises(RuntimeError, match="Notion date query has not confirmed"):
            update(next_steps)
        assert pending_path(DATABASE_KEY).exists()
    query_archived = read_case in ("archived_in_retrieval", "archived_in_query")
    if read_case == "different_page_in_query":
        with pytest.raises(RuntimeError, match="Notion date query has not confirmed"):
            update(next_steps)
        assert pending_path(DATABASE_KEY).exists()
    else:
        update(next_steps)
        assert not pending_path(DATABASE_KEY).exists()
    assert patches == expected_patches
