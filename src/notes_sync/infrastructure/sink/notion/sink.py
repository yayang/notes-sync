import json
import logging
from datetime import date
from math import inf
from time import monotonic
from typing import Any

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
    assert_no_pending, clear_pending, prepare_pending,
)
from notes_sync.infrastructure.sink.notion.sync_context_source import NotionSyncContextSource
from notes_sync.infrastructure.sink.notion.sync_context_trans import NotionSyncContextTrans
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

logger = logging.getLogger(__name__)

_RICH_TEXT_CONTENT_LIMIT = 2000
_RICH_TEXT_ARRAY_LIMIT = 100
_REQUEST_BYTES_LIMIT = 500_000


class NotionSink(DiarySink[dict[str, Any]]):
    """Notion API Sink with CREATE/UPDATE logic."""

    def __init__(
        self,
        token: str,
        db_id: str,
        *,
        dry_run: bool = False,
        retry: RetryConfig | None = None,
        context_source: NotionSyncContextSource | None = None,
    ):
        self.token = token
        self.db_id = db_id.replace("-", "").lower()
        self.dry_run = dry_run
        self.context_source = context_source or NotionSyncContextSource(
            token, self.db_id, retry=retry
        )
        if self.context_source.database_id != self.db_id:
            raise ValueError("Notion write and context source must use the same database")
        self.context_trans = NotionSyncContextTrans()
        self._writes_paused_until = 0.0
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }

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
            assert_no_pending(key)
            raw = self.context_source.fetch_raw_data(diary_date, diary_date)
            contexts = self.context_trans.to_context(raw)
            if any(day != diary_date for day in contexts):
                raise ValueError("Notion query returned a different diary date")
            current = contexts.get(diary_date) or DiarySyncContext()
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
            if current.has_time_entries and data.get(DiaryKey.TIME_ENTRIES) == "":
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
                self._update_page(current.remote_id, props, pending_key=key)

    @staticmethod
    def __plain_statistics(page: dict) -> str | None:
        """Maintenance only edits program-generated numeric lines in plain text."""
        items = page.get("properties", {}).get(DiaryKey.STATISTICS, {}).get("rich_text")
        if not isinstance(items, list):
            return None
        defaults = {"bold": False, "italic": False, "strikethrough": False,
                    "underline": False, "code": False, "color": "default"}
        result = []
        for item in items:
            if item.get("type", "text") != "text" or item.get("href"):
                return None
            text = item.get("text", {})
            if text.get("link") or any(value != defaults.get(key) for key, value in item.get("annotations", {}).items()):
                return None
            content = item.get("plain_text", text.get("content"))
            if not isinstance(content, str):
                return None
            result.append(content)
        return "".join(result)

    @staticmethod
    def __align_summary(props: dict[str, Any], steps: int | None) -> None:
        summary = props.get(DiaryKey.STATISTICS)
        if isinstance(summary, str):
            props[DiaryKey.STATISTICS] = with_steps_summary(summary, steps)

    def _create_page(
        self, diary_date: date, props: dict[str, Any], *, pending_key: str | None = None
    ) -> None:
        """POST to create a new page in Notion database."""
        url = "https://api.notion.com/v1/pages"
        body = {
            "parent": {"database_id": self.db_id},
            "properties": self.__build_notion_properties(diary_date, props),
        }
        if icon := props.get(DiaryKey.ICON):
            body["icon"] = {"type": "external", "external": {"url": icon}}

        self.__send_request("POST", url, body, pending_key=pending_key)
        logger.info(
            "[NotionSink] %s page for %s",
            "Would create" if self.dry_run else "Created",
            diary_date,
        )

    def _update_page(
        self, page_id: str, props: dict[str, Any], *, pending_key: str | None = None
    ) -> None:
        """PATCH to update an existing Notion page."""
        url = f"https://api.notion.com/v1/pages/{page_id}"
        body = {"properties": self.__build_notion_properties(None, props)}

        if icon := props.get(DiaryKey.ICON):
            body["icon"] = {"type": "external", "external": {"url": icon}}

        self.__send_request("PATCH", url, body, pending_key=pending_key)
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
        DiaryKey.STATUS,
    }

    def __build_notion_properties(
        self, diary_date: date | None, props: dict[str, Any]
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

            if key in self._SELECT_KEYS:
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
        self, method: str, url: str, body: dict, *, pending_key: str | None = None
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
                marker = prepare_pending(pending_key, method, url, payload) if pending_key else None
                try:
                    resp = client.request(
                        method, url, headers=self._headers, content=payload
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
            try:
                clear_pending(marker)
            except OSError as error:
                raise RuntimeError(
                    f"Cannot clear Notion pending write: {marker}"
                ) from error
        elif marker:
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
