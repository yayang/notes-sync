import datetime
import hashlib
import logging
import os
from base64 import b64encode
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import Any

import requests
from pydantic import BaseModel, ConfigDict, ValidationError

from notes_sync.config.settings import RetryConfig
from notes_sync.core.locking import filesystem_lock_path, target_lock
from notes_sync.core.protocols import DiarySource
from notes_sync.infrastructure.sources.toggl.source_trans import entry_bounds

logger = logging.getLogger(__name__)

_METADATA_TTL_SECONDS = 24 * 60 * 60
_DEFAULT_CROSS_DAY_BUFFER_DAYS = 2


class _Project(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    name: str
    client_id: str | None


class _Metadata(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)

    account_fingerprint: str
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
        cross_day_buffer_days: int = _DEFAULT_CROSS_DAY_BUFFER_DAYS,
    ):
        """Initialize Toggl Track v9 source with API token and optional metadata cache."""
        super().__init__(retry=retry)
        if cross_day_buffer_days < 0:
            raise ValueError("cross_day_buffer_days must not be negative")
        self.api_token = api_token
        self.cross_day_buffer_days = cross_day_buffer_days
        self.cache_path = cache_dir / "toggl_metadata.json" if cache_dir else None
        self._account_fingerprint = hashlib.sha256(api_token.encode("utf-8")).hexdigest()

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
        """Fetch time entries from Toggl Track API v9 for the given local date range."""
        if end_date < start_date:
            raise ValueError("end_date must not be before start_date")
        try:
            start_iso, end_iso = self._utc_query_range(start_date, end_date)
            entries = self._get(
                "https://api.track.toggl.com/api/v9/me/time_entries",
                params={"start_date": start_iso, "end_date": end_iso},
            )
            if not isinstance(entries, list):
                raise ValueError("Invalid Toggl time entries response")

            window_start = datetime.datetime.combine(
                start_date, datetime.time.min
            ).astimezone()
            window_end = datetime.datetime.combine(
                end_date + datetime.timedelta(days=1), datetime.time.min
            ).astimezone()

            selected = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Invalid Toggl time entry row")
                start, stop = entry_bounds(entry)
                if (
                    stop is None
                    or stop == start
                    or stop <= window_start
                    or start >= window_end
                ):
                    continue
                selected.append(entry)
            return self._hydrate_entries(selected)
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to fetch Toggl data: {e}")
            raise

    def _utc_query_range(
        self, start_date: datetime.date, end_date: datetime.date
    ) -> tuple[str, str]:
        """Convert local date window (with cross-day lookback buffer) to UTC ISO strings."""
        fetch_start = start_date - datetime.timedelta(days=self.cross_day_buffer_days)
        start_local = datetime.datetime.combine(
            fetch_start, datetime.time.min
        ).astimezone()
        end_local = datetime.datetime.combine(
            end_date + datetime.timedelta(days=1), datetime.time.min
        ).astimezone()
        return (
            start_local.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            end_local.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def _get(self, url: str, **kwargs: Any) -> Any:
        response = requests.get(url, headers=self.headers, timeout=(5, 30), **kwargs)
        response.raise_for_status()
        return response.json()

    def _hydrate_entries(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not any(entry.get("project_id") for entry in entries):
            return entries
        if self.cache_path is None:
            metadata = self._fetch_metadata()
            return [self._hydrate_entry(entry, metadata) for entry in entries]

        # Other invocations may share this cache even if their diaries differ.
        path = self.cache_path.parent.resolve() / self.cache_path.name
        with target_lock(f"toggl-metadata:{filesystem_lock_path(path)}"):
            cached = self._load_cache(path)
            if cached is not None:
                try:
                    return [self._hydrate_entry(entry, cached) for entry in entries]
                except _MissingMetadata:
                    logger.info("Refreshing Toggl metadata for a newly referenced project or client")

            metadata = self._fetch_metadata()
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

    def _fetch_metadata(self) -> _Metadata:
        fetched_at = int(time())
        clients = self._read_metadata("clients")
        projects = self._read_metadata("projects", params={"include_archived": "true"})
        return _Metadata(
            account_fingerprint=self._account_fingerprint,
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

    def _load_cache(self, path: Path) -> _Metadata | None:
        try:
            cached = _Metadata.model_validate_json(path.read_bytes())
        except (FileNotFoundError, ValidationError):
            # Legacy snapshots have no account scope or freshness.
            return None
        except OSError as error:
            logger.warning("Failed to read Toggl metadata cache: %s", error)
            return None
        age = int(time()) - cached.fetched_at
        if (
            cached.account_fingerprint == self._account_fingerprint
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
