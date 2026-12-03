import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any

from notes_sync.config.settings import RetryConfig
from notes_sync.core.protocols import DiarySource


logger = logging.getLogger(__name__)


def read_step_counts(path: Path, *, strict: bool = True) -> dict[date, int]:
    """Read daily cumulative samples, retaining the highest count for each date."""
    counts: dict[date, int] = {}
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw_day, raw_steps = line.split(",")
            day = date.fromisoformat(raw_day.strip())
            steps = int(raw_steps)
        except ValueError as error:
            if strict:
                raise ValueError(f"Invalid steps format at line {lineno}") from error
            logger.warning("Ignoring invalid steps sample at line %s", lineno)
            continue
        if steps < 0:
            if strict:
                raise ValueError(f"Negative steps at line {lineno}")
            logger.warning("Ignoring negative steps at line %s", lineno)
            continue
        counts[day] = max(counts.get(day, 0), steps)
    if strict and not counts:
        raise ValueError("Steps file is empty.")
    return counts


class StepsSource(DiarySource):
    def __init__(self, steps_file: Path | None, *, retry: RetryConfig | None = None):
        super().__init__(retry=retry)
        self.steps_file = steps_file

    def _do_fetch(self, start_date: date, end_date: date) -> list[Any]:
        if self.steps_file is None:
            return []
        try:
            counts = read_step_counts(self.steps_file, strict=False)
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError) as error:
            logger.warning("Cannot read optional steps file: %s", type(error).__name__)
            return []

        start = start_date.date() if isinstance(start_date, datetime) else start_date
        end = end_date.date() if isinstance(end_date, datetime) else end_date
        return [
            {"date": day.isoformat(), "steps": count}
            for day, count in counts.items()
            if start <= day <= end
        ]
