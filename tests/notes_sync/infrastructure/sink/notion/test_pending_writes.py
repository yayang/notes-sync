"""A later run must not replay a write while its previous result is unknown."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event

import httpx
import pytest

from notes_sync.core.locking import lock_directory
from notes_sync.infrastructure.sink.notion.pending_write import pending_path
from notes_sync.infrastructure.sink.notion.sink import NotionSink
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

DAY = date(2026, 1, 1)
KEY = "notion:db:2026-01-01"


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
