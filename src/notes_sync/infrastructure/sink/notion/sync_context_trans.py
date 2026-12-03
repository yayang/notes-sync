from datetime import date
from typing import Any

from notes_sync.core.protocols import DiarySyncContextTransformer
from notes_sync.infrastructure.sink.notion.mapping import DiaryKey
from notes_sync.models.models import DiarySyncContext


class NotionSyncContextTrans(DiarySyncContextTransformer):
    def to_context(self, raw_data: list[Any]) -> dict[date, DiarySyncContext]:
        result: dict[date, DiarySyncContext] = {}
        for page in raw_data:
            cur_date, remote_id = self.page_identity(page)
            props = page["properties"]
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
                status=self.__extract_status(props),
                steps=int(steps) if steps is not None else None,
                has_time_entries=self.__has_time_entries(props),
            )
        return result

    @staticmethod
    def page_identity(page: dict) -> tuple[date, str]:
        try:
            value = page["properties"][DiaryKey.DATE]["date"]["start"]
            diary_date = date.fromisoformat(value)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Notion page has no valid Date property") from error
        remote_id = page.get("id")
        if not isinstance(remote_id, str) or not remote_id:
            raise ValueError("Notion page has no valid identity")
        return diary_date, remote_id

    def __has_time_entries(self, props: dict) -> bool:
        entries = props.get(DiaryKey.TIME_ENTRIES, {}).get("rich_text", [])
        return any(
            item.get("plain_text", item.get("text", {}).get("content", "")).strip()
            for item in entries
        )

    @staticmethod
    def __extract_status(props: dict) -> str | None:
        if DiaryKey.STATUS not in props:
            return None
        status = props[DiaryKey.STATUS]
        if not isinstance(status, dict):
            raise ValueError("Notion Status property is invalid")
        status_type = status.get("type")
        if status_type is None and "type" not in status:
            status_type = "status" if "status" in status else "select"
        if status_type not in ("select", "status") or status_type not in status:
            raise ValueError("Notion Status property must be Select or Status")
        option = status[status_type]
        if option is None:
            return None
        name = option.get("name") if isinstance(option, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Notion Status option has no valid name")
        return name
