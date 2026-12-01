import logging
from datetime import date
from math import inf
from time import monotonic, sleep
from typing import Any

import httpx

from notes_sync.config.settings import RetryConfig
from notes_sync.core.protocols import DiarySyncContextSource

logger = logging.getLogger(__name__)


class NotionSyncContextSource(DiarySyncContextSource):
    def __init__(self, token: str, database_id: str, *, retry: RetryConfig | None = None):
        self.token = token
        self.database_id = database_id.replace("-", "").lower()
        config = retry or RetryConfig()
        self.limit = config.limit
        self.delay = config.delay
        self._blocked_until = 0.0

    def fetch_raw_data(self, start_date: date, end_date: date) -> list[Any]:
        # Retry only the failed, read-only page request, never an entire query.
        return self._do_fetch(start_date, end_date)

    def _check_cooldown(self) -> None:
        if monotonic() < self._blocked_until:
            raise RuntimeError("Notion query deferred by rate limit")

    @staticmethod
    def _retry_after(response: httpx.Response) -> float:
        try:
            error = response.json()
            details = error.get("additional_data", {})
            if details.get("rate_limit_reason") == "public_api_request_blocked":
                return inf
            delay = int(response.headers["Retry-After"])
            return float(delay) if delay >= 0 else inf
        except (KeyError, TypeError, ValueError, AttributeError):
            return inf

    def _send_request(self, url: str, headers: dict, body: dict) -> dict:
        for attempt in range(self.limit + 1):
            self._check_cooldown()
            try:
                with httpx.Client() as client:
                    response = client.post(url, headers=headers, json=body)
            except httpx.RequestError:
                if attempt == self.limit:
                    raise
                sleep(self.delay)
                continue

            if response.status_code == 200:
                data = response.json()
                if not isinstance(data, dict):
                    raise ValueError("Notion query returned an invalid response")
                return data

            retryable = response.status_code in (429, 529, 500, 502, 503, 504)
            delay: float = self.delay
            if response.status_code in (429, 529):
                delay = self._retry_after(response)
                self._blocked_until = max(self._blocked_until, monotonic() + delay)
                if delay > 60:
                    raise RuntimeError(
                        "Notion query deferred: Retry-After exceeds 60 seconds"
                    )
            if not retryable or attempt == self.limit:
                raise RuntimeError(f"Notion query failed: {response.status_code}")
            sleep(delay)
        raise RuntimeError("Notion query exhausted its retry budget")

    def _do_fetch(self, start_date: date, end_date: date) -> list[Any]:
        if start_date > end_date:
            raise ValueError("Notion query start must not be after end")
        url = f"https://api.notion.com/v1/databases/{self.database_id}/query"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        body: dict[str, Any] = {
            "filter": {
                "and": [
                    {"property": "Date", "date": {"on_or_after": start_date.isoformat()}},
                    {"property": "Date", "date": {"on_or_before": end_date.isoformat()}},
                ]
            },
            "page_size": 100,
        }
        results: list[Any] = []
        cursors: set[str] = set()
        # Exhausting the budget is an error, never a successful partial snapshot.
        for _ in range(100):
            data = self._send_request(url, headers, body)
            page = data.get("results")
            if not isinstance(page, list):
                raise ValueError("Notion query returned invalid results")
            has_more = data.get("has_more")
            if not isinstance(has_more, bool):
                raise ValueError("Notion query omitted pagination state")
            results.extend(page)
            if not has_more:
                return results
            cursor = data.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError("Notion query returned an invalid or repeated cursor")
            cursors.add(cursor)
            body["start_cursor"] = cursor
        raise RuntimeError("Notion query exceeded 100 pages")
