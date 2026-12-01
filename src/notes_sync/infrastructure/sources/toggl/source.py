import datetime
import json
import logging
from base64 import b64encode
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

from notes_sync.config.settings import RetryConfig
from notes_sync.core.protocols import DiarySource
from notes_sync.infrastructure.sources.toggl.reports import TogglReportsReader

logger = logging.getLogger(__name__)

# /api/v9/me/time_entries 时，返回的 JSON 只有基础 ID：
# project_id: 只有 ID
# workspace_id: 只有 ID, 暂时不考虑
# task_id: 只有 ID
# 服务应该先下载所有的 Project 和 Client 列表, 并缓存到服务中, 只有当遇到匹配不到的 project 和 workspace 时, 才去重新获取
# /api/v9/workspaces/me/projects
# /api/v9/workspaces/me/clients


# self._projects_cache = {
#     "101": {
#         "name": "Project Alpha",  # 项目本身的名字
#         "client_id": "201"       # 这个项目所属的客户 ID (用来去 _clients_cache 查客户名)
#     }
# }


class TogglSource(DiarySource):
    def __init__(
        self,
        api_token: str,
        cache_dir: Path | None = None,
        *,
        retry: RetryConfig | None = None,
        max_pages: int = 20,
        history_start: datetime.date | None = None,
    ):
        """Initializes the TogglBot with API token and headers."""
        super().__init__(retry=retry)
        self.api_token = api_token
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        self.max_pages = max_pages
        self.history_start = history_start
        self.cache_path = cache_dir / "toggl_metadata.json" if cache_dir else None

        # 缓存 Project 和 Client 元数据: 统一使用 str 类型的 ID
        self._projects_cache: dict[str, dict[str, Any]] = {}
        self._clients_cache: dict[str, str] = {}
        self._metadata_refreshed = False

        # 尝试从本地持久化缓存加载
        self._load_cache()

        # Toggl requires "api_token:api_token" base64 encoded for Basic Auth
        auth_str = f"{self.api_token}:api_token"
        self.headers = {
            "Content-Type": "application/json",
            "Authorization": "Basic "
            + b64encode(auth_str.encode("ascii")).decode("ascii"),
        }

    def _do_fetch(
        self, start_date: datetime.date, end_date: datetime.date
    ) -> list[Any]:
        """Fetches time entries from Toggl Track API for the given range."""
        self._metadata_refreshed = False
        try:
            history_start = self.history_start or start_date
            entries, watermark = self._fetch_report_history(history_start, end_date)
            window_start = datetime.datetime.combine(
                start_date, datetime.time.min
            ).astimezone()
            window_end = datetime.datetime.combine(
                end_date + datetime.timedelta(days=1), datetime.time.min
            ).astimezone()
            history_boundary = datetime.datetime.combine(
                history_start, datetime.time.min
            ).astimezone()
            selected = []
            for entry in entries:
                start = self._parse_timestamp(entry["start"])
                stop = self._entry_end(entry, start)
                if stop is None or stop <= window_start or start >= window_end:
                    continue
                if start < history_boundary:
                    if stop > history_boundary:
                        raise ValueError("Toggl entry crosses the confirmed history start; correct EARLIEST_SYNC_DATE")
                    continue
                selected.append(entry)
            hydrated = [self._hydrate_entry(entry) for entry in selected]
            self._assert_history_unchanged(watermark)
            return hydrated
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to fetch Toggl data: {e}")
            raise

    @staticmethod
    def _parse_timestamp(value: str) -> datetime.datetime:
        result = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("Toggl timestamps must include a timezone")
        return result.astimezone(datetime.timezone.utc)

    @classmethod
    def _entry_end(cls, entry: dict[str, Any], start: datetime.datetime):
        if entry.get("stop"):
            stop = cls._parse_timestamp(entry["stop"])
        else:
            duration = entry.get("duration")
            if duration is None or duration <= 0:
                return None
            stop = start + datetime.timedelta(seconds=duration)
        if stop < start:
            raise ValueError("Toggl entry ends before it starts")
        return stop

    def _get(self, url: str, **kwargs):
        response = requests.get(url, headers=self.headers, timeout=(5, 30), **kwargs)
        response.raise_for_status()
        return response.json()

    def _fetch_report_history(
        self, history_start: datetime.date, end_date: datetime.date
    ) -> tuple[list[dict[str, Any]], int]:
        """Read every workspace within the explicitly confirmed history boundary."""
        me, watermark = self._get_profile()
        if not isinstance(me, dict) or not isinstance(me.get("id"), int):
            raise ValueError("Toggl account identity is unavailable")
        profile_timezone = ZoneInfo(me.get("timezone") or "UTC")
        workspaces = self._get("https://api.track.toggl.com/api/v9/me/workspaces")
        if not isinstance(workspaces, list):
            raise ValueError("Invalid Toggl workspace list")
        workspace_ids = []
        for workspace in workspaces:
            if not isinstance(workspace, dict) or not isinstance(workspace.get("id"), int):
                raise ValueError("Toggl workspace identity is unavailable")
            workspace_ids.append(workspace["id"])
        first_instant = datetime.datetime.combine(history_start, datetime.time.min).astimezone()
        last_instant = datetime.datetime.combine(
            end_date + datetime.timedelta(days=1), datetime.time.min
        ).astimezone() - datetime.timedelta(microseconds=1)
        # Reports dates are in the entry creator's profile timezone, not the host's.
        report_start = first_instant.astimezone(profile_timezone).date() - datetime.timedelta(days=1)
        report_end = last_instant.astimezone(profile_timezone).date() + datetime.timedelta(days=1)
        entries = TogglReportsReader(self.headers, self.max_pages).fetch(
            me["id"], sorted(set(workspace_ids)), report_start, report_end
        )
        return entries, watermark

    def _get_profile(self) -> tuple[dict[str, Any], int]:
        """Anchor change detection to the server's clock before reading pages."""
        response = requests.get(
            "https://api.track.toggl.com/api/v9/me",
            headers=self.headers, timeout=(5, 30),
        )
        response.raise_for_status()
        try:
            server_time = parsedate_to_datetime(response.headers.get("Date", ""))
            if server_time.tzinfo is None:
                raise ValueError("HTTP Date has no timezone")
            watermark = int(server_time.astimezone(datetime.timezone.utc).timestamp()) - 1
            if watermark < 0:
                raise ValueError("HTTP Date is before the supported epoch")
        except (TypeError, ValueError, OverflowError) as error:
            raise ValueError("Toggl profile response requires a valid HTTP Date") from error
        profile = response.json()
        if not isinstance(profile, dict):
            raise ValueError("Toggl account identity is unavailable")
        return profile, watermark

    def _assert_history_unchanged(self, watermark: int) -> None:
        """Recent modifications (including deletes) invalidate a paginated snapshot."""
        changes = self._get(
            "https://api.track.toggl.com/api/v9/me/time_entries", params={"since": watermark}
        )
        if not isinstance(changes, list):
            raise ValueError("Invalid Toggl change-check response")
        if changes:
            raise ValueError("Toggl history changed during this scan; retry the sync")

    def fetch_projects(self) -> list[dict[str, Any]]:
        """获取用户在所有工作区下的所有项目，并更新缓存"""
        url = "https://api.track.toggl.com/api/v9/me/projects"
        try:
            resp = requests.get(
                url, headers=self.headers,
                params={"include_archived": "true"}, timeout=(5, 30)
            )
            resp.raise_for_status()
            projects = resp.json()
            # 填充缓存
            for p in projects:
                self._projects_cache[str(p["id"])] = {
                    "name": p["name"],
                    "client_id": str(p.get("client_id"))
                    if p.get("client_id") is not None
                    else None,
                }
            self._save_cache()
            return projects
        except Exception as e:
            logger.warning(f"Failed to fetch globally accessible projects: {e}")
            raise

    def fetch_clients(self) -> list[dict[str, Any]]:
        """获取用户在所有工作区下的所有客户，并更新缓存"""
        url = "https://api.track.toggl.com/api/v9/me/clients"
        try:
            resp = requests.get(url, headers=self.headers, timeout=(5, 30))
            resp.raise_for_status()
            clients = resp.json()
            # 填充缓存
            for c in clients:
                self._clients_cache[str(c["id"])] = c["name"]
            self._save_cache()
            return clients
        except Exception as e:
            logger.warning(f"Failed to fetch globally accessible clients: {e}")
            raise

    def _hydrate_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """
        补全单条数据: 利用缓存填充名称。
        如果遇到未知的 Project ID, 则触发一次性全局刷新。
        """
        item = entry.copy()
        pid = item.get("project_id")
        if not pid:
            return item

        pid_str = str(pid)

        # 懒加载 (Lazy Loading) 策略：
        # 如果缓存中没有该项目，且该分录确实有项目 ID，则刷新一次全局元数据
        cached = self._projects_cache.get(pid_str)
        client_id = cached.get("client_id") if cached else None
        needs_refresh = cached is None or (
            client_id is not None and client_id not in self._clients_cache
        )
        if needs_refresh and not self._metadata_refreshed:
            logger.info(f"Project ID {pid_str} not in cache. Refreshing metadata...")
            self._metadata_refreshed = True
            self.fetch_clients()
            self.fetch_projects()

        p_info = self._projects_cache.get(pid_str)
        if p_info:
            item["project_name"] = p_info["name"]
            cid_str = p_info.get("client_id")
            if cid_str:
                if cid_str not in self._clients_cache:
                    raise ValueError(f"Toggl client {cid_str} is unavailable; refusing unknown classification")
                item["client_name"] = self._clients_cache[cid_str]
            else:
                logger.warning(f"Client ID {cid_str} not found.")
        else:
            raise ValueError(f"Toggl project {pid_str} is unavailable; refusing unknown classification")

        return item

    def _load_cache(self) -> None:
        """从本地磁盘加载元数据缓存"""
        if not self.cache_path or not self.cache_path.exists():
            return

        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                self._projects_cache = data.get("projects", {})
                self._clients_cache = data.get("clients", {})
                logger.info(f"Loaded Toggl metadata from cache: {self.cache_path}")
        except Exception as e:
            logger.warning(f"Failed to load Toggl cache: {e}")

    def _save_cache(self) -> None:
        """将当前内存中的元数据缓存写回磁盘"""
        if not self.cache_path:
            return

        try:
            # 确保父目录存在
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            data = {"projects": self._projects_cache, "clients": self._clients_cache}
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved Toggl metadata to cache: {self.cache_path}")
        except Exception as e:
            logger.warning(f"Failed to save Toggl cache: {e}")
