from datetime import date
from typing import Any, Optional

from notes_sync.core.protocols import DiarySyncContextTransformer
from notes_sync.infrastructure.sink.notion.mapping import DiaryKey
from notes_sync.models.models import DiarySyncContext


class NotionSyncContextTrans(DiarySyncContextTransformer):
    def to_context(self, raw_data: list[Any]) -> dict[date, DiarySyncContext]:
        result: dict[date, DiarySyncContext] = {}
        for page in raw_data:
            props = page.get("properties", {})
            try:
                value = props[DiaryKey.DATE]["date"]["start"]
                cur_date = date.fromisoformat(value)
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError("Notion page has no valid Date property") from error
            remote_id = page.get("id")
            if not isinstance(remote_id, str) or not remote_id:
                raise ValueError("Notion page has no valid identity")
            if cur_date in result:
                raise ValueError(f"Multiple Notion pages for {cur_date}")
            steps = props.get(DiaryKey.STEPS, {}).get("number")
            if steps is not None and (
                isinstance(steps, bool)
                or not isinstance(steps, (int, float))
                or steps < 0
                or int(steps) != steps
            ):
                raise ValueError(f"Invalid Notion Steps for {cur_date}")
            result[cur_date] = DiarySyncContext(
                remote_id=remote_id,
                status=self.__extract_select(props, DiaryKey.STATUS),
                steps=int(steps) if steps is not None else None,
                has_time_entries=self.__has_time_entries(props),
            )
        return result

    def __has_time_entries(self, props: dict) -> bool:
        entries = props.get(DiaryKey.TIME_ENTRIES, {}).get("rich_text", [])
        return any(
            item.get("plain_text", item.get("text", {}).get("content", "")).strip()
            for item in entries
        )

    def __extract_select(self, props: dict, key: str) -> Optional[str]:
        return (props.get(key, {}).get("select") or {}).get("name")
