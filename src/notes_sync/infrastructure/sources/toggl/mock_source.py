from datetime import date, datetime, timedelta
from typing import Any

from notes_sync.core.protocols import DiarySource


class TogglMockSource(DiarySource):
    def _do_fetch(self, start_date: date, end_date: date) -> list[Any]:
        """Generate each requested local day without performing network I/O."""
        result = []
        current = start_date
        while current <= end_date:
            for index, (start_hour, end_hour, description, project, tags) in enumerate([
                (0, 8, "Sleep", "💤 Sleep", []),
                (9, 13, "Coding Feature X", "💻 Develop", ["DeepWork"]),
                (20, 22, "Watch Movie", "🍿 被动娱乐", ["Relax"]),
            ]):
                start = datetime.combine(current, datetime.min.time()).replace(hour=start_hour).astimezone()
                stop = datetime.combine(current, datetime.min.time()).replace(hour=end_hour).astimezone()
                result.append({
                    "id": current.toordinal()*10 + index,
                    "start": start.isoformat(), "stop": stop.isoformat(),
                    "duration": int(stop.timestamp() - start.timestamp()),
                    "description": description, "project_name": project, "tags": tags,
                })
            current += timedelta(days=1)
        return result
