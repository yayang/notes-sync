from datetime import date, datetime, timedelta, timezone
from math import isfinite
from typing import Any

from notes_sync.core.protocols import DiarySourceTransformer
from notes_sync.models.models import Diary, TimeEntry


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Toggl timestamp must be text")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid Toggl timestamp") from error
    if result.tzinfo is None:
        raise ValueError("Toggl timestamps must include a timezone")
    return result.astimezone(timezone.utc)


def entry_bounds(entry: dict[str, Any]) -> tuple[datetime, datetime | None]:
    """Return UTC bounds. Only an explicit running timer has no end."""
    start = _parse_timestamp(entry.get("start"))
    duration = entry.get("duration")
    if duration is not None and (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or (isinstance(duration, float) and not isfinite(duration))
    ):
        raise ValueError("Toggl duration must be a finite number")

    if entry.get("stop") is not None:
        end = _parse_timestamp(entry["stop"])
        if duration is not None and duration < 0:
            raise ValueError("Toggl entry has both a stop and a running duration")
    else:
        if duration is None:
            raise ValueError("Toggl entry is missing both stop and duration")
        if duration < 0:
            return start, None
        try:
            end = start + timedelta(seconds=duration)
        except OverflowError as error:
            raise ValueError("Toggl duration exceeds the supported date range") from error
    if end < start:
        raise ValueError("Toggl entry ends before it starts")
    return start, end


class TogglSourceTransformer(DiarySourceTransformer):
    def to_internal_model(self, raw_data: list[dict[str, Any]]) -> dict[date, Diary]:
        """Aggregates raw Toggl time entries by date. Cross-day entries are split at midnight."""
        diary_map: dict[date, Diary] = {}

        for entry in raw_data:
            start, end = entry_bounds(entry)
            if end is None or end == start:
                continue

            base_entry = TimeEntry(
                start=start.astimezone(),
                end=end.astimezone(),
                duration=int((end - start).total_seconds()),
                content=entry.get("description", "No Description"),
                category=entry.get("client_name", "No Client"),
                sub_category=entry.get("project_name", "No Project"),
                tags=[] if entry.get("tags") is None else entry["tags"],
            )

            for split_entry in self.__split_overnight(base_entry):
                local_date = split_entry.start.date()
                if local_date not in diary_map:
                    diary_map[local_date] = Diary(
                        date=datetime.combine(local_date, datetime.min.time()),
                        time_entries=[],
                    )
                diary_map[local_date].time_entries.append(split_entry)

        for diary in diary_map.values():
            diary.time_entries.sort(key=lambda x: x.start)

        return diary_map

    def __split_overnight(self, entry: TimeEntry) -> list[TimeEntry]:
        """Split on every local midnight, never creating a zero-length next day."""
        result = []
        start, end = entry.start, entry.end
        while start < end:
            next_day = start.date() + timedelta(days=1)
            midnight = datetime.combine(next_day, datetime.min.time()).astimezone()
            stop = min(midnight, end)
            result.append(entry.model_copy(update={
                "start": start,
                "end": stop,
                "duration": int((stop.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds()),
            }))
            start = stop
        return result
