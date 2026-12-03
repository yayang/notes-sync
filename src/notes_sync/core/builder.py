import logging
from datetime import date

from notes_sync.config.settings import GlobalSettings, get_settings
from notes_sync.core.protocols import (
    DiaryEnricher,
    DiarySink,
    DiarySinkTransformer,
    DiarySource,
    DiarySourceTransformer,
    DiarySyncContextSource,
    DiarySyncContextTransformer,
)
from notes_sync.infrastructure.processors.sleep.enricher import SleepEnricher
from notes_sync.infrastructure.processors.statistics.enricher import StatisticsEnricher
from notes_sync.infrastructure.processors.step_enricher import StepsEnricher
from notes_sync.infrastructure.processors.summary.enricher import SummaryEnricher
from notes_sync.infrastructure.processors.visual_enricher import VisualEnricher
from notes_sync.infrastructure.processors.weather.enricher import WeatherEnricher
from notes_sync.infrastructure.sink.notion.sink import NotionSink
from notes_sync.infrastructure.sink.notion.sink_trans import NotionDiaryTrans
from notes_sync.infrastructure.sink.notion.sync_context_source import (
    NotionSyncContextSource,
)
from notes_sync.infrastructure.sink.notion.sync_context_trans import (
    NotionSyncContextTrans,
)
from notes_sync.infrastructure.sink.obsidian.sink import ObsidianSink
from notes_sync.infrastructure.sink.obsidian.sink_trans import ObsidianDiaryTrans
from notes_sync.infrastructure.sink.obsidian.sync_context_source import (
    ObsidianSyncContextSource,
)
from notes_sync.infrastructure.sink.obsidian.sync_context_trans import (
    ObsidianSyncContextTrans,
)
from notes_sync.infrastructure.sources.steps.source import StepsSource
from notes_sync.infrastructure.sources.toggl.mock_source import TogglMockSource
from notes_sync.infrastructure.sources.toggl.source import TogglSource
from notes_sync.infrastructure.sources.toggl.source_trans import TogglSourceTransformer
from notes_sync.models.schema import SinkName, SourceName

logger = logging.getLogger(__name__)


class SourceProvider:
    def __init__(
        self,
        source: DiarySource,
        s_trans: DiarySourceTransformer,
    ):
        self.source = source
        self.s_trans = s_trans


class SinkProvider:
    def __init__(
        self,
        name: SinkName,
        sink: DiarySink,
        s_trans: DiarySinkTransformer,
        ctx_source: DiarySyncContextSource,
        ctx_trans: DiarySyncContextTransformer,
    ):
        self.name = name
        self.sink = sink
        self.s_trans = s_trans
        self.ctx_source = ctx_source
        self.ctx_trans = ctx_trans


def _create_toggl_source(settings: GlobalSettings) -> SourceProvider:
    """内部工厂：处理具体的 Toggl 构造逻辑"""
    source: DiarySource | None = None
    s = settings
    if s.USE_MOCK_SOURCE:
        source = TogglMockSource(retry=s.retry)
    else:
        source = TogglSource(api_token=s.TOGGL_API_TOKEN, cache_dir=None if s.DRY_RUN else s.CACHE_DIR, retry=s.retry, history_start=date.fromisoformat(s.EARLIEST_SYNC_DATE))
    return SourceProvider(source, TogglSourceTransformer())


SOURCE_FACTORY = {SourceName.TOGGL: _create_toggl_source}


def _create_notion_sink(s: GlobalSettings) -> SinkProvider:
    context_source = NotionSyncContextSource(
        s.NOTION_TOKEN, s.NOTION_DATABASE_ID,
        retry=s.retry, data_source_id=s.NOTION_DATA_SOURCE_ID,
    )
    return SinkProvider(
        SinkName.NOTION,
        NotionSink(
            s.NOTION_TOKEN, s.NOTION_DATABASE_ID, dry_run=s.DRY_RUN, retry=s.retry,
            context_source=context_source, data_source_id=s.NOTION_DATA_SOURCE_ID,
        ),
        NotionDiaryTrans(),
        context_source,
        NotionSyncContextTrans(),
    )


SINK_FACTORY = {
    SinkName.NOTION: _create_notion_sink,
    SinkName.OBSIDIAN: lambda s: SinkProvider(
        SinkName.OBSIDIAN,
        ObsidianSink(s.OBSIDIAN_VAULT_PATH, dry_run=s.DRY_RUN),
        ObsidianDiaryTrans(),
        ObsidianSyncContextSource(s.OBSIDIAN_VAULT_PATH),
        ObsidianSyncContextTrans(),
    ),
}


def get_source_provider(source_name: SourceName, settings: GlobalSettings | None = None) -> SourceProvider:
    settings = settings or get_settings()
    factory = SOURCE_FACTORY.get(source_name)

    if not factory:
        raise ValueError(f"Unsupported source type: {source_name}")

    # 如果是 MOCK 模式，打一行日志（可选）
    if settings.USE_MOCK_SOURCE:
        logger.info(f"USING MOCK SOURCE FOR {source_name.value}")

    return factory(settings)


def get_enrichers(source_provider: SourceProvider, settings: GlobalSettings | None = None) -> list[DiaryEnricher]:
    settings = settings or get_settings()
    enrichers: list[DiaryEnricher] = [
        SleepEnricher(
            source_provider.source,
            source_provider.s_trans,
        ),
        StatisticsEnricher(),
        SummaryEnricher(),
        WeatherEnricher(settings),
        VisualEnricher(settings.DATE_ICON_BASE_URL),
    ]
    if settings.STEPS_DATA_FILE is not None:
        enrichers.insert(0, StepsEnricher(StepsSource(settings.STEPS_DATA_FILE, retry=settings.retry)))
    # 使用 (priority, original_index) 元组作为排序键，确保稳定性
    return [
        e
        for i, e in sorted(
            enumerate(enrichers), key=lambda p: (getattr(p[1], "priority", 100), p[0])
        )
    ]


def get_sink_providers(sink_names: list[SinkName], settings: GlobalSettings | None = None) -> list[SinkProvider]:
    settings = settings or get_settings()
    providers = []

    for s_name in sink_names:
        provider = SINK_FACTORY[s_name](settings)
        provider.ctx_source.limit = settings.retry.limit
        provider.ctx_source.delay = settings.retry.delay
        providers.append(provider)

    return providers
