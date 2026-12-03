import logging
from datetime import date, datetime, timedelta
from time import sleep

from notes_sync.config.settings import GlobalSettings, get_settings
from notes_sync.core.builder import SinkProvider, SourceProvider
from notes_sync.core.protocols import (
    SINK_RETRY_DELAY_SECONDS,
    DiaryEnricher,
    DiarySyncGuard,
    RetryableSinkError,
)
from notes_sync.models.models import Diary, DiarySyncContext
from notes_sync.models.schema import SyncAction

logger = logging.getLogger(__name__)


def sync_window(days: int, earliest: date) -> tuple[date, date] | None:
    if days < 0:
        raise ValueError("Lookback days must not be negative")
    end = date.today()
    if earliest > end:
        logger.info("No dates are eligible for synchronization")
        return None
    start = end - timedelta(days=min(days, (end - earliest).days))
    return start, end


class SyncDiaryWorkflow:
    def __init__(
        self,
        source_provider: SourceProvider,
        enrichers: list[DiaryEnricher],
        sync_guard: DiarySyncGuard,
        sink_providers: list[SinkProvider],
        *,
        settings: GlobalSettings | None = None,
    ):
        self.source = source_provider.source
        self.s_trans = source_provider.s_trans
        self.sync_guard = sync_guard
        self.enrichers = enrichers
        self.sink_providers = sink_providers
        self.settings = settings

    def run(self, days: int) -> None:
        earliest_date = date.fromisoformat((self.settings or get_settings()).EARLIEST_SYNC_DATE)
        window = sync_window(days, earliest_date)
        if window is not None:
            self.run_window(*window)

    def run_window(self, start: date, end: date) -> None:
        logger.info("--- Starting Sync for %s to %s ---", start, end)
        self._execute_sync_cycle(start, end)

    def _execute_sync_cycle(self, start: date, end: date):
        try:
            # Step 1: Fetch Raw Data
            context_start = start - timedelta(days=1)
            raw_data = self.source.fetch_raw_data(context_start, end)
            # Step 2: Source -> Internal Model
            base_mapping = self.s_trans.to_internal_model(raw_data)

            # Hydrate missing dates for the full range
            base_mapping = {day: diary for day, diary in base_mapping.items() if context_start <= day <= end}
            self._hydrate_missing_dates(base_mapping, context_start, end)

            # Step 3: Enrich
            for enricher in self.enrichers:
                enricher.enrich(base_mapping, start, end)

            # Step 4 & 5: Process Sinks (Strategy + Transform + Sink)
            write_mapping = {day: diary for day, diary in base_mapping.items() if start <= day <= end}
            self._process_sink_providers(write_mapping, start, end)

        except Exception as e:
            logger.critical(f"[FatalError] Cycle failed for {start}: {e}")
            raise

    def _hydrate_missing_dates(
        self, base_mapping: dict[date, Diary], start: date, end: date
    ) -> None:
        """
        Ensure `base_mapping` contains a Diary object for every date from start to end.
        If a date is missing (e.g., no time entries in Toggl), create an empty placeholder Diary.
        """

        curr = start
        while curr <= end:
            if curr not in base_mapping:
                base_mapping[curr] = Diary(
                    date=datetime.combine(curr, datetime.min.time()),
                    time_entries=[],
                )
            curr += timedelta(days=1)

    def _process_sink_providers(
        self, base_mapping: dict[date, Diary], start: date, end: date
    ):
        failures = []
        for chnl in self.sink_providers:
            try:
                ctx_raw = chnl.ctx_source.fetch_raw_data(start, end)
                contexts = chnl.ctx_trans.to_context(ctx_raw)
            except Exception as e:
                logger.error(f"[ProviderError] {chnl.name} failed: {e}")
                failures.append(f"{chnl.name}: {e}")
                continue

            for day, diary in base_mapping.items():
                if not start <= day <= end:
                    raise ValueError("Attempted to write outside the sync window")
                context = contexts.get(day) or DiarySyncContext()
                if context.error:
                    failures.append(f"{chnl.name}/{day}: {context.error}")
                    continue
                try:
                    self.__sync_diary(chnl, day, diary, context, ctx_raw)
                except Exception as e:
                    logger.error("[SinkError] %s failed for %s: %s", chnl.name, day, e)
                    failures.append(f"{chnl.name}/{day}: {e}")

        if failures:
            raise RuntimeError("; ".join(failures))

    def __sync_diary(
        self, provider: SinkProvider, day: date, diary: Diary, context: DiarySyncContext,
        raw_context: list,
    ) -> None:
        try:
            # Record what this read proved before the guard can skip the write.
            provider.sink.observe_context(day, raw_context)
            self.__write_diary(provider, day, diary, context)
        except RetryableSinkError as error:
            logger.warning("[SinkRetry] %s for %s: %s", provider.name, day, error)
            sleep(SINK_RETRY_DELAY_SECONDS)
            raw_context = provider.ctx_source.fetch_raw_data(day, day)
            contexts = provider.ctx_trans.to_context(raw_context)
            provider.sink.observe_context(day, raw_context)
            self.__write_diary(
                provider, day, diary, contexts.get(day) or DiarySyncContext()
            )

    def __write_diary(
        self, provider: SinkProvider, day: date, diary: Diary, context: DiarySyncContext
    ) -> None:
        if context.error:
            raise ValueError(context.error)
        diary.sync_contexts[provider.name] = context
        decision = self.sync_guard.evaluate(diary, context)
        if decision.action == SyncAction.SKIP:
            return

        data = provider.s_trans.transform(diary, decision)
        provider.sink.sink_data(day, data, context, decision)
