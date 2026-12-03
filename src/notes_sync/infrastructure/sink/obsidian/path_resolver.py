"""
Path resolution for Obsidian diary files.

Sub-path structure:
    70_Journal/{YYYY}/{MM}/{YYYY-MM-DD}.md
"""

from collections.abc import Iterator
from datetime import date
from pathlib import Path


class ObsidianPathResolver:
    """Resolves file paths for Obsidian diary entries."""

    def __init__(self, vault_path: str | Path):
        self.vault_path = Path(vault_path)
        self.journal_path = self.vault_path / "70_Journal"

    def get_diary_path(self, diary_date: date) -> Path:
        """Calculate the full path for a diary file based on date."""
        return self._month_path(diary_date.year, diary_date.month) / f"{diary_date.isoformat()}.md"

    def iter_month_paths(self, start: date, end: date) -> Iterator[Path]:
        """Yield the diary directories touched by an inclusive date window."""
        if start > end:
            return
        year, month = start.year, start.month
        while (year, month) <= (end.year, end.month):
            yield self._month_path(year, month)
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)

    def _month_path(self, year: int, month: int) -> Path:
        return self.journal_path / str(year) / f"{month:02d}"

    def exists(self, diary_date: date) -> bool:
        """Check if the diary file exists for the given date."""
        return self.get_diary_path(diary_date).exists()
