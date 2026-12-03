import json
import logging
import re
from datetime import date
from math import inf
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID

import httpx

from notes_sync.config.settings import RetryConfig
from notes_sync.core.locking import target_lock
from notes_sync.core.write_policy import is_archived, monotonic_steps
from notes_sync.core.protocols import (
    SINK_RETRY_DELAY_SECONDS,
    DiarySink,
    RetryableSinkError,
)
from notes_sync.infrastructure.sink.formatting import with_steps_summary
from notes_sync.infrastructure.sink.notion.mapping import DiaryKey
from notes_sync.infrastructure.sink.notion.pending_write import (
    clear_pending,
    load_pending,
    matches_patch_expectation,
    page_version,
    patch_expectation,
    patch_projection_fingerprint,
    pending_path,
    plain_rich_text,
    prepare_pending,
    record_pending_response,
)
from notes_sync.infrastructure.sink.notion.sync_context_source import NotionSyncContextSource
from notes_sync.infrastructure.sink.notion.sync_context_trans import NotionSyncContextTrans
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

logger = logging.getLogger(__name__)

_RICH_TEXT_CONTENT_LIMIT = 2000
_RICH_TEXT_ARRAY_LIMIT = 100
_REQUEST_BYTES_LIMIT = 500_000
# Allow Notion to return its write outcome at the end of its 60-second window.
_WRITE_TIMEOUT = httpx.Timeout(5.0, read=65.0)
_PAGES_URL = "https://api.notion.com/v1/pages"
_SAVED_WRITE_GUIDANCE = [
    "Read the object again to confirm the saved change.",
    "Do not repeat the write.",
]


def _safe_tracking_id(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    return None


def _resource_id(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) not in (32, 36):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _response_evidence(response: httpx.Response, method: str) -> dict:
    evidence: dict[str, Any] = {"status_code": response.status_code}
    try:
        body = response.json() if len(response.content) <= 65_536 else None
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}
    request_id = (
        _safe_tracking_id(body.get("request_id"))
        or _safe_tracking_id(response.headers.get("X-Request-Id"))
        or _safe_tracking_id(response.headers.get("Request-Id"))
    )
    if request_id is not None:
        evidence["request_id"] = request_id
    additional_data = body.get("additional_data")
    if isinstance(additional_data, dict):
        committed_id = _resource_id(additional_data.get("committed_resource_id"))
        if committed_id is not None:
            evidence["committed_resource_id"] = committed_id
        if (
            method == "PATCH" and response.status_code == 503
            and body.get("code") == "service_unavailable"
            and additional_data.get("retry_guidance") == _SAVED_WRITE_GUIDANCE
        ):
            evidence["patch_saved"] = True
    return evidence


class NotionSink(DiarySink[dict[str, Any]]):
    """Notion API Sink with CREATE/UPDATE logic."""

    def __init__(
        self,
        token: str,
        db_id: str,
        *,
        data_source_id: str | None = None,
        dry_run: bool = False,
        retry: RetryConfig | None = None,
        context_source: NotionSyncContextSource | None = None,
    ):
        self.token = token
        self.db_id = db_id.replace("-", "").lower()
        self.data_source_id = (
            data_source_id.replace("-", "").lower() if data_source_id is not None else None
        )
        self.dry_run = dry_run
        self.context_source = context_source or NotionSyncContextSource(
            token, self.db_id, data_source_id=self.data_source_id, retry=retry
        )
        if self.context_source.database_id != self.db_id:
            raise ValueError("Notion write and context source must use the same database")
        if self.context_source.data_source_id != self.data_source_id:
            raise ValueError("Notion write and context source must use the same data source")
        self.context_trans = NotionSyncContextTrans()
        self._writes_paused_until = 0.0
        self._headers = {**self.context_source.headers, "Authorization": f"Bearer {token}"}

    def sink_data(
        self,
        diary_date: date,
        data: dict[str, Any],
        context: DiarySyncContext,
        sync_decision: SyncDecision,
    ) -> None:
        if sync_decision.action == SyncAction.SKIP:
            return
        if monotonic() < self._writes_paused_until:
            raise RuntimeError("Notion write deferred by rate limit")
        key = f"notion:{self.db_id}:{diary_date.isoformat()}"
        with target_lock(key):
            marker = pending_path(key)
            pending = load_pending(marker)
            confirmed_write = None
            if pending is not None:
                confirmed_write = self.__confirm_pending_write(marker, key, diary_date, pending)
                if confirmed_write is None and (
                    self.__pending_page_id(key, pending) is None or self.__saved_patch_proof(pending) is None
                ):
                    raise RuntimeError(f"Notion write result requires reconciliation: {marker}")
            raw = self.context_source.fetch_raw_data(diary_date, diary_date)
            contexts = self.context_trans.to_context(raw)
            if any(day != diary_date for day in contexts):
                raise ValueError("Notion query returned a different diary date")
            current = contexts.get(diary_date) or DiarySyncContext()
            preserve_time_entries = current.has_time_entries and data.get(DiaryKey.TIME_ENTRIES) == ""
            verified_page = None
            if pending is not None:
                if pending.get("method") == "PATCH":
                    pending = self.__remember_query_steps(marker, key, raw, current)
                if confirmed_write is None:
                    raise RuntimeError(f"Notion write result requires reconciliation: {marker}")
                if not self.__query_observes_saved_write(
                    raw, current, confirmed_write, diary_date, pending,
                ):
                    if (
                        pending.get("method") == "POST"
                        and sync_decision.action == SyncAction.CREATE
                        and not current.remote_id
                    ):
                        logger.info("[NotionSink] Diary creation confirmed by page ID for %s", diary_date)
                        return
                    raise RuntimeError(
                        f"Notion date query has not confirmed the saved write; reconciliation pending: {marker}"
                    )
                if (
                    sync_decision.action == SyncAction.UPDATE
                    and not is_archived(current.status)
                    and not preserve_time_entries
                    and DiaryKey.STATISTICS not in data
                    and monotonic_steps(current.steps, data.get(DiaryKey.STEPS)) != current.steps
                    and self.__plain_statistics(raw[0]) != self.__plain_statistics(confirmed_write)
                ):
                    raise RuntimeError(
                        f"Notion Statistics disagree between page and date query; reconciliation pending: {marker}"
                    )
                self.__clear_pending(marker)
                if pending.get("method") == "PATCH":
                    verified_page = raw[0]

            if is_archived(current.status):
                logger.info("[NotionSink] Preserve archived diary %s", diary_date)
                return
            if sync_decision.action == SyncAction.CREATE:
                if current.remote_id:
                    logger.info("[NotionSink] Diary already exists for %s", diary_date)
                    return
                props = dict(data)
                if DiaryKey.STEPS in props:
                    props[DiaryKey.STEPS] = monotonic_steps(None, props[DiaryKey.STEPS])
                self.__align_summary(props, props.get(DiaryKey.STEPS))
                self._create_page(diary_date, props, pending_key=key)
                return
            if sync_decision.action != SyncAction.UPDATE:
                raise ValueError(f"Unsupported Notion write action: {sync_decision.action}")
            if not current.remote_id:
                raise RuntimeError(f"Notion diary disappeared for {diary_date}")
            if preserve_time_entries:
                logger.warning(
                    "[NotionSink] Preserve existing time entries for %s", diary_date
                )
                return
            props = dict(data)
            # Status is owned by the user. A stale source default cannot reopen a page.
            props.pop(DiaryKey.STATUS, None)
            proposed = monotonic_steps(current.steps, props.get(DiaryKey.STEPS))
            if DiaryKey.STEPS in props:
                if proposed is None or proposed == current.steps:
                    props.pop(DiaryKey.STEPS)
                else:
                    props[DiaryKey.STEPS] = proposed
            if (
                DiaryKey.STATISTICS not in props
                and DiaryKey.STEPS in props
                and proposed != current.steps
            ):
                stored = self.__plain_statistics(raw[0])
                if stored is not None:
                    aligned = with_steps_summary(stored, proposed, only_existing_numeric=True)
                    if aligned != stored:
                        props[DiaryKey.STATISTICS] = aligned
            self.__align_summary(props, proposed)
            if props:
                self._update_page(
                    current.remote_id, props, pending_key=key, diary_date=diary_date,
                    verified_page=verified_page,
                )

    def observe_context(self, diary_date: date, raw_data: list[Any]) -> None:
        """Persist a trustworthy higher step bound seen by a read that may skip the write."""
        if self.dry_run:
            return
        raw = [page for page in raw_data if self.context_trans.page_identity(page)[0] == diary_date]
        current = self.context_trans.to_context(raw).get(diary_date)
        if current is None:
            return
        key = f"notion:{self.db_id}:{diary_date.isoformat()}"
        with target_lock(key):
            marker = pending_path(key)
            pending = load_pending(marker)
            if (
                pending is None
                or pending.get("method") != "PATCH"
                or self.__pending_page_id(key, pending) is None
                or self.__saved_patch_proof(pending) is None
            ):
                return
            self.__remember_query_steps(marker, key, raw, current)

    def __remember_query_steps(
        self,
        marker: Path,
        key: str,
        raw: list[Any],
        current: DiarySyncContext,
    ) -> dict:
        # The exact retrieval may have updated its proof in this same attempt.
        record = load_pending(marker)
        if record is None:
            raise RuntimeError(f"Notion pending write is missing: {marker}")
        proof = self.__saved_patch_proof(record)
        committed_id = self.__pending_page_id(key, record)
        if proof is None or committed_id is None:
            raise RuntimeError(f"Invalid Notion PATCH proof; reconciliation pending: {marker}")
        evidence = record["response"]
        observation = evidence.get("query_step_observation", {})
        floor = observation.get("step_floor") if isinstance(observation, dict) else None
        observed_version = page_version(observation.get("last_edited_time")) if isinstance(observation, dict) else None
        if "query_step_observation" in evidence and (
            type(floor) is not int or floor < 0 or observed_version is None
        ):
            raise RuntimeError(f"Invalid Notion query step observation; reconciliation pending: {marker}")

        if (
            len(raw) != 1 or current.steps is None
            or _resource_id(current.remote_id) != committed_id
            or not self.__has_target_parent(raw[0])
        ):
            return record
        steps_property = raw[0]["properties"][DiaryKey.STEPS]
        if steps_property.get("type", "number") != "number":
            return record
        query_version = page_version(raw[0].get("last_edited_time"))
        verified_version = page_version(proof.get("last_edited_time"))
        verified_steps = proof.get("step_floor")
        known_floor = monotonic_steps(verified_steps, floor)
        if (
            query_version is None or verified_version is None or query_version < verified_version
            or (observed_version is not None and query_version < observed_version)
            or monotonic_steps(known_floor, current.steps) == known_floor
        ):
            return record

        # A non-older same-page query can establish a step bound without confirming the PATCH.
        try:
            return record_pending_response(marker, {**evidence, "query_step_observation": {
                "step_floor": current.steps,
                "last_edited_time": query_version.isoformat(),
            }})
        except OSError as error:
            raise RuntimeError(f"Cannot save Notion query step observation: {marker}") from error

    def __query_observes_saved_write(
        self,
        raw: list[Any],
        current: DiarySyncContext,
        page: dict,
        diary_date: date,
        record: dict,
    ) -> bool:
        verified = self.context_trans.to_context([page])[diary_date]
        # The date query must see the exact page and all protections observed by retrieval.
        if (
            _resource_id(current.remote_id) != _resource_id(verified.remote_id)
            or monotonic_steps(current.steps, verified.steps) != current.steps
            or (is_archived(verified.status) and not is_archived(current.status))
            or (verified.has_time_entries and not current.has_time_entries)
        ):
            return False
        if record["method"] != "PATCH":
            return True
        expectation = record["response"]["patch_expectation"]
        queried = raw[0]
        verified_version = page_version(page.get("last_edited_time"))
        query_version = page_version(queried.get("last_edited_time"))
        observation = record["response"].get("query_step_observation")
        if observation is not None:
            floor = observation["step_floor"]
            observed_version = page_version(observation["last_edited_time"])
            if (
                not self.__has_target_parent(queried)
                or observed_version is None or verified_version is None or query_version is None
                or min(verified_version, query_version) < observed_version
                or monotonic_steps(current.steps, floor) != current.steps
                or monotonic_steps(verified.steps, floor) != verified.steps
            ):
                return False
        if matches_patch_expectation(page, expectation):
            if verified_version and query_version and query_version < verified_version:
                return False
            return matches_patch_expectation(queried, expectation)

        # A superseding edit requires the exact retrieval and date query to agree.
        fingerprint = patch_projection_fingerprint(page, expectation, allow_newer_values=True)
        query_fingerprint = patch_projection_fingerprint(queried, expectation, allow_newer_values=True)
        return (
            verified_version is not None and verified_version == query_version
            and fingerprint is not None and fingerprint == query_fingerprint
            and current.steps == verified.steps
            and is_archived(current.status) == is_archived(verified.status)
            and current.has_time_entries == verified.has_time_entries
        )

    @staticmethod
    def __plain_statistics(page: dict) -> str | None:
        """Maintenance only edits program-generated numeric lines in plain text."""
        property_value = page.get("properties", {}).get(DiaryKey.STATISTICS)
        return plain_rich_text(property_value.get("rich_text")) if isinstance(property_value, dict) else None

    @staticmethod
    def __align_summary(props: dict[str, Any], steps: int | None) -> None:
        summary = props.get(DiaryKey.STATISTICS)
        if isinstance(summary, str):
            props[DiaryKey.STATISTICS] = with_steps_summary(summary, steps)

    def _create_page(
        self, diary_date: date, props: dict[str, Any], *, pending_key: str | None = None
    ) -> None:
        """POST to create a new page in Notion database."""
        parent = (
            {"type": "data_source_id", "data_source_id": self.data_source_id}
            if self.data_source_id
            else {"database_id": self.db_id}
        )
        status_type = (
            self.context_source.fetch_status_type() if DiaryKey.STATUS in props else "select"
        )
        body = {
            "parent": parent,
            "properties": self.__build_notion_properties(diary_date, props, status_type=status_type),
        }
        if icon := props.get(DiaryKey.ICON):
            body["icon"] = {"type": "external", "external": {"url": icon}}

        self.__send_request("POST", _PAGES_URL, body, pending_key=pending_key, diary_date=diary_date)
        logger.info(
            "[NotionSink] %s page for %s",
            "Would create" if self.dry_run else "Created",
            diary_date,
        )

    def _update_page(
        self,
        page_id: str,
        props: dict[str, Any],
        *,
        pending_key: str | None = None,
        diary_date: date | None = None,
        verified_page: dict | None = None,
    ) -> None:
        """PATCH to update an existing Notion page."""
        url = f"{_PAGES_URL}/{page_id}"
        body = {"properties": self.__build_notion_properties(None, props)}

        if icon := props.get(DiaryKey.ICON):
            body["icon"] = {"type": "external", "external": {"url": icon}}

        if verified_page is not None and matches_patch_expectation(verified_page, patch_expectation(body)):
            return
        self.__send_request("PATCH", url, body, pending_key=pending_key, diary_date=diary_date)
        logger.info(
            "[NotionSink] %s page %s",
            "Would update" if self.dry_run else "Updated",
            page_id,
        )

    # Keys that need select type formatting
    _SELECT_KEYS = {
        DiaryKey.BED_STATUS_PREV,
        DiaryKey.GETUP_STATUS,
        DiaryKey.WEATHER,
    }

    def __build_notion_properties(
        self, diary_date: date | None, props: dict[str, Any], *, status_type: str = "select"
    ) -> dict[str, Any]:
        """Convert flat props dict to Notion API property format."""
        notion_props: dict[str, Any] = {}

        # Title property - Name (only for create, using date mention)
        if diary_date:
            notion_props[DiaryKey.NAME] = {
                "title": [
                    {
                        "type": "mention",
                        "mention": {
                            "type": "date",
                            "date": {"start": diary_date.isoformat()},
                        },
                    }
                ]
            }
            # Also set Date property
            notion_props[DiaryKey.DATE] = {"date": {"start": diary_date.isoformat()}}

        for key, value in props.items():
            if key in (DiaryKey.ICON, DiaryKey.DATE, DiaryKey.NAME):
                continue

            if key == DiaryKey.STATUS:
                notion_props[key] = {status_type: {"name": str(value)}}
            elif key in self._SELECT_KEYS:
                # Select type (for status fields)
                notion_props[key] = {"select": {"name": str(value)}}
            elif isinstance(value, (int, float)):
                # Number type
                notion_props[key] = {"number": value}
            elif isinstance(value, str):
                notion_props[key] = {"rich_text": self.__rich_text(key, value)}

        return notion_props

    def __rich_text(self, key: str, value: str) -> list[dict[str, dict[str, str]]]:
        """Keep each chunk within the limit even when counted as UTF-16."""
        chunks = []
        start = units = 0
        for index, char in enumerate(value):
            width = 2 if ord(char) > 0xFFFF else 1
            if units + width > _RICH_TEXT_CONTENT_LIMIT:
                chunks.append(value[start:index])
                if len(chunks) == _RICH_TEXT_ARRAY_LIMIT:
                    raise ValueError(
                        f"Notion rich text for {key} exceeds {_RICH_TEXT_ARRAY_LIMIT} elements"
                    )
                start = index
                units = 0
            units += width
        chunks.append(value[start:])
        return [{"text": {"content": chunk}} for chunk in chunks]

    def __send_request(
        self,
        method: str,
        url: str,
        body: dict,
        *,
        pending_key: str | None = None,
        diary_date: date | None = None,
    ) -> dict:
        if monotonic() < self._writes_paused_until:
            raise RuntimeError("Notion write deferred by rate limit")

        payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > _REQUEST_BYTES_LIMIT:
            raise ValueError("Notion request exceeds 500000 bytes")
        if self.dry_run:
            logger.info("[NotionSink] Dry run: %s %s", method, url)
            return {}
        marker = None
        try:
            with httpx.Client() as client:
                if pending_key is not None:
                    marker = prepare_pending(
                        pending_key, method, url, payload, data_source_id=self.data_source_id
                    )
                try:
                    resp = client.request(
                        method, url, headers=self._headers, content=payload,
                        timeout=_WRITE_TIMEOUT,
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                    if marker:
                        clear_pending(marker)
                        marker = None
                    raise RetryableSinkError(f"Notion connection failed: {error}") from error
        except BaseException as error:
            if marker and not isinstance(error, Exception):
                logger.error("Notion write requires reconciliation: %s", marker)
                raise
            if marker:
                raise RuntimeError(
                    f"Notion write result requires reconciliation: {marker}"
                ) from error
            raise

        known_rejection = resp.status_code in (400, 401, 403, 404, 409, 422, 429, 529)
        if marker and (resp.status_code in (200, 201) or known_rejection):
            self.__clear_pending(marker)
        elif marker:
            try:
                evidence = _response_evidence(resp, method)
                if evidence.get("patch_saved") is True:
                    expectation = patch_expectation(body)
                    if expectation is not None:
                        evidence["patch_expectation"] = expectation
                record = record_pending_response(marker, evidence)
            except OSError as error:
                raise RuntimeError(f"Cannot save Notion pending write evidence: {marker}") from error
            if pending_key is not None and diary_date is not None:
                confirmed = self.__confirm_pending_write(marker, pending_key, diary_date, record)
                if confirmed is not None:
                    # A later writer clears this only after the date query has caught up.
                    return confirmed
            raise RuntimeError(
                f"Notion write result requires reconciliation: {marker} "
                f"(HTTP {resp.status_code})"
            )

        if resp.status_code in (200, 201):
            return resp.json()

        logger.error("[NotionSink] %s failed: %s", method, resp.status_code)
        message = f"Notion API failed: {resp.status_code}"
        if resp.status_code in (429, 529):
            delay = self.__rate_limit_delay(resp)
            self._writes_paused_until = monotonic() + delay
            if delay <= SINK_RETRY_DELAY_SECONDS:
                raise RetryableSinkError(message)
        raise RuntimeError(message)

    def __pending_page_id(self, key: str, record: dict) -> str | None:
        if (
            self.dry_run
            or record.get("version") != 1
            or record.get("target") != key
            or record.get("data_source_id") != self.data_source_id
        ):
            return None
        evidence = record.get("response")
        if not isinstance(evidence, dict) or evidence.get("status_code") != 503:
            return None
        method = record.get("method")
        url = record.get("url")
        if method == "POST" and url == _PAGES_URL:
            return _resource_id(evidence.get("committed_resource_id"))
        if (
            method == "PATCH"
            and evidence.get("patch_saved") is True
            and isinstance(evidence.get("patch_expectation"), dict)
            and isinstance(url, str)
            and url.startswith(f"{_PAGES_URL}/")
        ):
            return _resource_id(url.removeprefix(f"{_PAGES_URL}/"))
        return None

    @staticmethod
    def __saved_patch_proof(record: dict) -> dict | None:
        evidence = record.get("response")
        if record.get("method") != "PATCH" or not isinstance(evidence, dict):
            return None
        proof, expectation = evidence.get("patch_confirmation"), evidence.get("patch_expectation")
        if not isinstance(proof, dict) or not isinstance(expectation, dict):
            return None
        digest = expectation.get("sha256")
        floor = proof.get("step_floor")
        if not isinstance(digest, str) or proof.get("sha256") != digest:
            return None
        if floor is not None and (type(floor) is not int or floor < 0):
            return None
        return proof

    def __confirm_pending_write(
        self, marker: Path, key: str, diary_date: date, record: dict,
    ) -> dict | None:
        """Read the exact page only when Notion supplies evidence of commitment."""
        committed_id = self.__pending_page_id(key, record)
        if committed_id is None:
            return None
        try:
            page = self.context_source.fetch_page(committed_id)
            actual_date, page_id = self.context_trans.page_identity(page)
        except (httpx.RequestError, RuntimeError, ValueError):
            return None
        if (
            actual_date != diary_date
            or _resource_id(page_id) != committed_id
            or not self.__has_target_parent(page)
        ):
            return None
        if record["method"] == "PATCH" and not self.__verify_pending_patch(marker, page, diary_date, record["response"]):
            return None
        return page

    def __has_target_parent(self, page: dict) -> bool:
        parent = page.get("parent")
        if not isinstance(parent, dict) or page.get("object") != "page":
            return False
        parent_key = "data_source_id" if self.data_source_id else "database_id"
        expected_parent = _resource_id(self.data_source_id or self.db_id)
        return (
            parent.get("type") == parent_key
            and expected_parent is not None
            and _resource_id(parent.get(parent_key)) == expected_parent
            and _resource_id(parent.get("database_id")) == _resource_id(self.db_id)
        )

    def __verify_pending_patch(self, marker: Path, page: dict, diary_date: date, evidence: dict) -> bool:
        expectation = evidence["patch_expectation"]
        expected_digest = expectation.get("sha256")
        if not isinstance(expected_digest, str):
            return False
        version = page_version(page.get("last_edited_time"))
        try:
            steps = self.context_trans.to_context([page])[diary_date].steps
        except (ValueError, TypeError, KeyError):
            return False

        has_confirmation = "patch_confirmation" in evidence
        fingerprint = patch_projection_fingerprint(page, expectation, allow_newer_values=has_confirmation)
        if fingerprint is None:
            return False
        exact = fingerprint == expected_digest
        if has_confirmation:
            proof = evidence["patch_confirmation"]
            if not isinstance(proof, dict) or proof.get("sha256") != expected_digest:
                return False
            floor = proof.get("step_floor")
            if floor is not None and (type(floor) is not int or floor < 0 or steps is None or steps < floor):
                return False
            previous_value = proof.get("last_edited_time")
            previous = page_version(previous_value)
            if previous_value is not None and previous is None:
                return False
            if previous is not None:
                if version is None or version < previous:
                    return False
                if version == previous:
                    if fingerprint != proof.get("observed_sha256", expected_digest):
                        return False
                    if steps == floor:
                        return True
            else:
                if not exact:
                    return False
                if version is None and steps == floor:
                    return True
        elif not exact:
            return False

        proof = {
            "sha256": expected_digest,
            "last_edited_time": version.isoformat() if version is not None else None,
            "step_floor": steps,
        }
        if not exact:
            # Keep the newest retrieval even if the date query is still lagging.
            proof["observed_sha256"] = fingerprint
        try:
            record_pending_response(marker, {**evidence, "patch_confirmation": proof})
        except OSError as error:
            raise RuntimeError(f"Cannot save Notion PATCH confirmation: {marker}") from error
        return True

    @staticmethod
    def __clear_pending(marker: Path) -> None:
        try:
            clear_pending(marker)
        except OSError as error:
            raise RuntimeError(f"Cannot clear Notion pending write: {marker}") from error

    def __rate_limit_delay(self, response: httpx.Response) -> float:
        """Return the cooldown or defer writes for the rest of this run."""
        try:
            delay = float(int(response.headers.get("Retry-After", "")))
            error = response.json()
        except (ValueError, OverflowError):
            return inf
        if not isinstance(error, dict) or delay < 0:
            return inf
        details = error.get("additional_data")
        if (
            isinstance(details, dict)
            and details.get("rate_limit_reason") == "public_api_request_blocked"
        ):
            return inf
        return delay
