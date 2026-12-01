from datetime import date, datetime, timedelta, timezone
from typing import Any

from notes_sync.core.protocols import DiarySourceTransformer
from notes_sync.models.models import Diary, TimeEntry


class TogglSourceTransformer(DiarySourceTransformer):
    def to_internal_model(self, raw_data: list[dict[str, Any]]) -> dict[date, Diary]:
        """Aggregates raw Toggl time entries by date. Cross-day entries are split at midnight."""
        diary_map: dict[date, Diary] = {}

        for entry in raw_data:
            duration = entry.get("duration")
            if duration is not None and not isinstance(duration, (int, float)):
                raise ValueError("Toggl duration must be numeric")
            if not entry.get("stop") and (duration is None or duration <= 0):
                # An active timer is not yet a completed interval.
                continue
            # Parse UTC times and convert to local timezone
            start_dt = datetime.fromisoformat(
                entry["start"].replace("Z", "+00:00")
            ).astimezone()
            end_dt = (
                datetime.fromisoformat(
                    entry["stop"].replace("Z", "+00:00")
                ).astimezone()
                if entry.get("stop")
                else (start_dt.astimezone(timezone.utc) + timedelta(seconds=float(duration or 0))).astimezone()
            )
            if end_dt <= start_dt:
                if end_dt == start_dt:
                    continue
                raise ValueError("Toggl entry ends before it starts")

            base_entry = TimeEntry(
                start=start_dt,
                end=end_dt,
                duration=int((end_dt.astimezone(timezone.utc) - start_dt.astimezone(timezone.utc)).total_seconds()),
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
