import datetime
import logging
import os
from base64 import b64encode
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Any
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel, ConfigDict, ValidationError

from notes_sync.config.settings import RetryConfig
from notes_sync.core.locking import filesystem_lock_path, target_lock
from notes_sync.core.protocols import DiarySource
from notes_sync.infrastructure.sources.toggl.reports import TogglReportsReader
from notes_sync.infrastructure.sources.toggl.source_trans import entry_bounds

logger = logging.getLogger(__name__)

_METADATA_TTL_SECONDS = 60 * 60


class _Project(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    name: str
    client_id: str | None


class _Metadata(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    user_id: int
    workspace_ids: list[int]
    fetched_at: int
    projects: dict[str, _Project]
    clients: dict[str, str]


class _MissingMetadata(ValueError):
    pass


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
        try:
            history_start = self.history_start or start_date
            entries, watermark, user_id, workspace_ids = self._fetch_report_history(
                history_start, end_date
            )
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
                start, stop = entry_bounds(entry)
                if (
                    stop is None or stop == start or stop <= window_start or start >= window_end
                ):
                    continue
                if start < history_boundary:
                    if stop > history_boundary:
                        raise ValueError("Toggl entry crosses the confirmed history start; correct EARLIEST_SYNC_DATE")
                    continue
                selected.append(entry)
            hydrated = self._hydrate_entries(selected, user_id, workspace_ids)
            self._assert_history_unchanged(watermark)
            return hydrated
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to fetch Toggl data: {e}")
            raise

    def _get(self, url: str, **kwargs):
        response = requests.get(url, headers=self.headers, timeout=(5, 30), **kwargs)
        response.raise_for_status()
        return response.json()

    def _fetch_report_history(
        self, history_start: datetime.date, end_date: datetime.date
    ) -> tuple[list[dict[str, Any]], int, int, list[int]]:
        """Read every workspace within the explicitly confirmed history boundary."""
        me, watermark = self._get_profile()
        if not isinstance(me, dict) or type(me.get("id")) is not int:
            raise ValueError("Toggl account identity is unavailable")
        profile_timezone = ZoneInfo(me.get("timezone") or "UTC")
        workspaces = self._get("https://api.track.toggl.com/api/v9/me/workspaces")
        if not isinstance(workspaces, list):
            raise ValueError("Invalid Toggl workspace list")
        workspace_ids = []
        for workspace in workspaces:
            if not isinstance(workspace, dict) or type(workspace.get("id")) is not int:
                raise ValueError("Toggl workspace identity is unavailable")
            workspace_ids.append(workspace["id"])
        first_instant = datetime.datetime.combine(history_start, datetime.time.min).astimezone()
        last_instant = datetime.datetime.combine(
            end_date + datetime.timedelta(days=1), datetime.time.min
        ).astimezone() - datetime.timedelta(microseconds=1)
        # Reports dates are in the entry creator's profile timezone, not the host's.
        report_start = first_instant.astimezone(profile_timezone).date() - datetime.timedelta(days=1)
        report_end = last_instant.astimezone(profile_timezone).date() + datetime.timedelta(days=1)
        workspace_ids = sorted(set(workspace_ids))
        entries = TogglReportsReader(self.headers, self.max_pages).fetch(
            me["id"], workspace_ids, report_start, report_end
        )
        return entries, watermark, me["id"], workspace_ids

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

    def _hydrate_entries(
        self, entries: list[dict[str, Any]], user_id: int, workspace_ids: list[int]
    ) -> list[dict[str, Any]]:
        if not any(entry.get("project_id") for entry in entries):
            return entries
        if self.cache_path is None:
            metadata = self._fetch_metadata(user_id, workspace_ids)
            return [self._hydrate_entry(entry, metadata) for entry in entries]

        # Other invocations may share this cache even if their diaries differ.
        path = self.cache_path.parent.resolve() / self.cache_path.name
        with target_lock(f"toggl-metadata:{filesystem_lock_path(path)}"):
            cached = self._load_cache(path, user_id, workspace_ids)
            if cached is not None:
                try:
                    return [self._hydrate_entry(entry, cached) for entry in entries]
                except _MissingMetadata:
                    logger.info("Refreshing Toggl metadata for a newly referenced project or client")

            metadata = self._fetch_metadata(user_id, workspace_ids)
            hydrated = [self._hydrate_entry(entry, metadata) for entry in entries]
            self._save_cache(path, metadata)
            return hydrated

    @staticmethod
    def _hydrate_entry(entry: dict[str, Any], metadata: _Metadata) -> dict[str, Any]:
        project_id = entry.get("project_id")
        if not project_id:
            return entry
        project = metadata.projects.get(str(project_id))
        if project is None:
            raise _MissingMetadata(
                f"Toggl project {project_id} is unavailable; refusing unknown classification"
            )
        item = {**entry, "project_name": project.name}
        if project.client_id is not None:
            client_name = metadata.clients.get(project.client_id)
            if client_name is None:
                raise _MissingMetadata(
                    f"Toggl client {project.client_id} is unavailable; refusing unknown classification"
                )
            item["client_name"] = client_name
        return item

    def _fetch_metadata(self, user_id: int, workspace_ids: list[int]) -> _Metadata:
        fetched_at = int(time())
        clients = self._read_metadata("clients")
        projects = self._read_metadata("projects", params={"include_archived": "true"})
        return _Metadata(
            user_id=user_id,
            workspace_ids=workspace_ids,
            fetched_at=fetched_at,
            clients={key: row["name"] for key, row in clients.items()},
            projects={
                key: _Project(
                    name=row["name"],
                    client_id=str(row["client_id"]) if row.get("client_id") is not None else None,
                )
                for key, row in projects.items()
            },
        )

    def _read_metadata(self, kind: str, **kwargs: Any) -> dict[str, dict[str, Any]]:
        rows = self._get(f"https://api.track.toggl.com/api/v9/me/{kind}", **kwargs)
        if not isinstance(rows, list):
            raise ValueError(f"Invalid Toggl {kind} metadata response")
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise ValueError(f"Invalid Toggl {kind} metadata row")
            identity = row.get("id")
            if type(identity) not in (int, str) or not str(identity).strip():
                raise ValueError(f"Invalid Toggl {kind} metadata identity")
            if str(identity) in result:
                raise ValueError(f"Duplicate Toggl {kind} metadata identity")
            result[str(identity)] = row
        return result

    @staticmethod
    def _load_cache(path: Path, user_id: int, workspace_ids: list[int]) -> _Metadata | None:
        try:
            cached = _Metadata.model_validate_json(path.read_bytes())
        except (FileNotFoundError, ValidationError):
            # Legacy snapshots have no account, workspace set, or freshness.
            return None
        except OSError as error:
            logger.warning("Failed to read Toggl metadata cache: %s", error)
            return None
        age = int(time()) - cached.fetched_at
        if (
            cached.user_id == user_id
            and cached.workspace_ids == workspace_ids
            and 0 <= age < _METADATA_TTL_SECONDS
        ):
            return cached
        return None

    @staticmethod
    def _save_cache(path: Path, metadata: _Metadata) -> None:
        temporary: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                stream.write(metadata.model_dump_json())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except OSError as error:
            logger.warning("Failed to save Toggl metadata cache: %s", error)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning("Failed to remove staged Toggl cache file: %s", error)
