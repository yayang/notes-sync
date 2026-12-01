from datetime import time
import re

from notes_sync.models.models import TimeEntry


def with_steps_summary(text: str, steps: int | None, *, only_existing_numeric: bool = False) -> str:
    """Display the count accepted by the commit boundary in generated statistics."""
    prefix = "🚶 步数:"
    pattern = re.compile(r"🚶 步数: (?:\d{1,3}(?:,\d{3})*|\d+) steps")
    original = text.splitlines()
    if only_existing_numeric and not any(pattern.fullmatch(line) for line in original):
        return text
    lines = [line for line in original if not pattern.fullmatch(line)]
    if steps is not None:
        lines.append(f"{prefix} {steps:,} steps")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def format_time_range(entry: TimeEntry) -> str:
    """Display a midnight end as 23:59 without changing the recorded interval."""
    start = entry.start.strftime("%H:%M")
    end = entry.end.strftime("%H:%M")
    if entry.end.date() > entry.start.date() and entry.end.time() == time.min:
        end = "23:59"
    return f"{start}-{end}"
