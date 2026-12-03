"""Bounded reads of the caller's Reports API history."""

from datetime import date, timedelta
from typing import Any

import requests


class TogglReportsReader:
    def __init__(self, headers: dict[str, str], max_pages: int):
        self.headers = headers
        self.max_pages = max_pages

    def fetch(
        self, user_id: int, workspace_ids: list[int], start: date, end: date
    ) -> list[dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        pages = 0
        for workspace_id in workspace_ids:
            for window_start, window_end in self._windows(start, end):
                cursor: dict[str, int] = {}
                seen_cursors = set()
                seen_entries: set[str] = set()
                while True:
                    if pages >= self.max_pages:
                        raise ValueError(
                            f"Toggl history exceeds the {self.max_pages}-page safety budget; "
                            "refusing a partial snapshot"
                        )
                    seen_cursors.add(tuple(sorted(cursor.items())))
                    body = {
                        "start_date": window_start.isoformat(),
                        "end_date": window_end.isoformat(),
                        "user_ids": [user_id],
                        "grouped": False,
                        "enrich_response": True,
                        "rounding": 0,
                        "order_by": "date",
                        "order_dir": "ASC",
                        "page_size": 1000,
                        **cursor,
                    }
                    response = requests.post(
                        "https://api.track.toggl.com/reports/api/v3/"
                        f"workspace/{workspace_id}/search/time_entries",
                        headers=self.headers, json=body, timeout=(5, 30),
                    )
                    pages += 1
                    response.raise_for_status()
                    rows = response.json()
                    if not isinstance(rows, list):
                        raise ValueError("Invalid Toggl Reports response")
                    added = 0
                    for row in rows:
                        for entry in self._normalize(row, user_id, workspace_id):
                            identity = str(entry["id"])
                            if identity in entries and entries[identity] != entry:
                                raise ValueError("Toggl history changed during this scan")
                            entries[identity] = entry
                            if identity not in seen_entries:
                                seen_entries.add(identity)
                                added += 1
                    next_cursor = self._next_cursor(response)
                    if not next_cursor:
                        break
                    if (
                        not added
                        or tuple(sorted(next_cursor.items())) in seen_cursors
                    ):
                        raise ValueError("Toggl Reports pagination made no progress")
                    cursor = next_cursor
        return list(entries.values())

    @staticmethod
    def _windows(start: date, end: date):
        """Inclusive windows <=365 days, with one shared boundary day."""
        if end <= start:
            raise ValueError("Toggl Reports needs an increasing date range")
        current = start
        while current < end:
            stop = min(current + timedelta(days=364), end)
            yield current, stop
            current = stop

    @staticmethod
    def _next_cursor(response: requests.Response) -> dict[str, int]:
        result = {}
        for header, field in [
            ("X-Next-ID", "first_id"),
            ("X-Next-Row-Number", "first_row_number"),
            ("X-Next-Timestamp", "first_timestamp"),
        ]:
            value = response.headers.get(header)
            if value is None or value == "":
                continue
            try:
                number = int(value)
            except (TypeError, ValueError) as error:
                raise ValueError("Invalid Toggl Reports pagination cursor") from error
            if number < 0:
                raise ValueError("Invalid Toggl Reports pagination cursor")
            result[field] = number
        return result

    @staticmethod
    def _normalize(row: Any, user_id: int, workspace_id: int):
        if not isinstance(row, dict) or row.get("user_id") != user_id:
            raise ValueError("Toggl Reports returned data outside the current account")
        intervals = row.get("time_entries")
        if not isinstance(intervals, list) or not intervals:
            raise ValueError("Toggl Reports row must contain time_entries")
        for interval in intervals:
            if not isinstance(interval, dict) or interval.get("id") is None:
                raise ValueError("Toggl Reports time entry must have an identity")
            if not isinstance(interval.get("start"), str):
                raise ValueError("Toggl Reports time entry must have a start")
            seconds = interval.get("seconds")
            yield {
                "id": interval["id"],
                "start": interval["start"],
                "stop": interval.get("stop"),
                "duration": interval.get("duration") if seconds is None else seconds,
                "description": row.get("description"),
                "project_id": row.get("project_id"),
                "workspace_id": workspace_id,
                "user_id": user_id,
                "tags": row.get("tags", row.get("tag_names", [])),
            }
