from datetime import date
from typing import Any

from notes_sync.core.protocols import DiarySyncContextTransformer
from notes_sync.core.write_policy import is_archived
from notes_sync.infrastructure.sink.obsidian.document import has_time_entries, parse_document
from notes_sync.infrastructure.sink.obsidian.mapping import DiaryKey
from notes_sync.models.models import DiarySyncContext


class ObsidianSyncContextTrans(DiarySyncContextTransformer):
    """Read protection facts without treating malformed frontmatter as empty state."""

    def to_context(self, raw_data: list[Any]) -> dict[date, DiarySyncContext]:
        result = {}
        for entry in raw_data:
            cur_date = entry.get("date")
            if not cur_date:
                continue
            file_path = entry.get("file_path")
            if entry.get("error"):
                result[cur_date] = DiarySyncContext(remote_id=file_path, error=entry["error"])
                continue
            content = entry.get("content")
            try:
                metadata, body = parse_document(content) if file_path else ({}, "")
                status = metadata.get(DiaryKey.STATUS)
                has_entries = not is_archived(status) and has_time_entries(body)
            except (ValueError, TypeError) as error:
                result[cur_date] = DiarySyncContext(remote_id=file_path, error=str(error))
                continue
            result[cur_date] = DiarySyncContext(
                remote_id=file_path,
                status=status,
                steps=metadata.get(DiaryKey.STEPS),
                has_time_entries=has_entries,
            )
        return result
