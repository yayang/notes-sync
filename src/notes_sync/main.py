import logging
from contextlib import ExitStack
from datetime import date

from notes_sync.config.settings import GlobalSettings, get_settings
from notes_sync.core.builder import (
    get_enrichers,
    get_sink_providers,
    get_source_provider,
)
from notes_sync.core.create_diary_workflow import CreateDiaryWorkflow
from notes_sync.core.diary_workflow import SyncDiaryWorkflow, sync_window
from notes_sync.core.guard import DefaultDiarySyncGuard
from notes_sync.core.locking import filesystem_lock_path, target_lock
from notes_sync.core.logger import setup_logging
from notes_sync.infrastructure.sink.obsidian.path_resolver import ObsidianPathResolver
from notes_sync.models.schema import SinkName, SourceName

logger = logging.getLogger("notes_sync")


def run_sync_task(settings: GlobalSettings) -> None:
    """Keep overlapping runs in source-read order for each destination."""
    window = sync_window(settings.LOOKBACK_WINDOW_DAYS, date.fromisoformat(settings.EARLIEST_SYNC_DATE))
    if window is None:
        return

    with ExitStack() as locks:
        if not settings.DRY_RUN:
            database = settings.NOTION_DATABASE_ID.replace("-", "").lower()
            paths = ObsidianPathResolver(settings.OBSIDIAN_VAULT_PATH).iter_month_paths(*window)
            months = {filesystem_lock_path(path) for path in paths}
            locks.enter_context(target_lock(f"sync:notion:{database}"))
            for month in sorted(months):
                locks.enter_context(target_lock(f"sync:obsidian-month:{month}"))

        source = get_source_provider(SourceName.TOGGL, settings)
        workflow = SyncDiaryWorkflow(
            source,
            get_enrichers(source, settings),
            DefaultDiarySyncGuard(),
            get_sink_providers([SinkName.NOTION, SinkName.OBSIDIAN], settings),
            settings=settings,
        )
        workflow.run_window(*window)


def main(settings: GlobalSettings | None = None) -> None:
    if settings is None:
        settings = get_settings()

    setup_logging(settings.log)

    run_sync_task(settings)


def create_diary(
    settings: GlobalSettings | None = None, diary_date: date | None = None
) -> None:
    """Create today's missing diary entries without running sync enrichers."""
    if settings is None:
        settings = get_settings()

    setup_logging(settings.log)
    target_date = diary_date or date.today()
    if target_date < date.fromisoformat(settings.EARLIEST_SYNC_DATE):
        logger.info("Diary date %s is before EARLIEST_SYNC_DATE; skipping", target_date)
        return

    workflow = CreateDiaryWorkflow(
        get_sink_providers([SinkName.NOTION, SinkName.OBSIDIAN], settings)
    )
    workflow.run(target_date)


if __name__ == "__main__":
    main()
