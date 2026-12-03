from datetime import date
from unittest.mock import Mock

import pytest

from notes_sync.core.builder import SinkProvider, SourceProvider
from notes_sync.core.diary_workflow import SyncDiaryWorkflow
from notes_sync.core.guard import DefaultDiarySyncGuard
from notes_sync.infrastructure.sink.obsidian.document import parse_document
from notes_sync.infrastructure.sink.obsidian.sink import ObsidianSink
from notes_sync.infrastructure.sink.obsidian.sink_trans import ObsidianDiaryTrans
from notes_sync.infrastructure.sink.obsidian.sync_context_source import ObsidianSyncContextSource
from notes_sync.infrastructure.sink.obsidian.sync_context_trans import ObsidianSyncContextTrans
from notes_sync.infrastructure.sources.toggl.source_trans import TogglSourceTransformer
from notes_sync.models.models import Diary, DiarySyncContext
from notes_sync.models.schema import SinkName, SyncAction, SyncDecision

DAY = date(2026, 1, 1)


def generated():
    from datetime import datetime
    return ObsidianDiaryTrans().transform(Diary(date=datetime(2026, 1, 1)), SyncDecision())


def test_indented_yaml_separator_cannot_hide_archived_state(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    original = '---\nnote: |\n  ---\nstatus: archived\nsteps: 2000\n---\n# manual\n'
    path.write_text(original)
    assert parse_document(original)[0]['status'] == 'archived'
    sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))
    assert path.read_text() == original


@pytest.mark.parametrize(('opening', 'closing'), [('%%', '%%'), ('<!--', '-->')])
def test_statistics_heading_in_comment_preserves_manual_records(tmp_path, opening, closing):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    path.write_text(f'---\ndate: 2026-01-01\n---\n## 📝 记录\n{opening}\n## 📊 Statistics\n{closing}\nKEEP_MANUAL\n## 📊 Statistics\n🎯 专注(1.0h)\n')
    sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))
    assert 'KEEP_MANUAL' in path.read_text()
    assert '🎯 专注(1.0h)' not in path.read_text()


def test_fence_info_containing_comment_does_not_expose_example_headings(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    path.write_text('---\ndate: 2026-01-01\n---\n## 📝 记录\n```markdown <!--\n-->\n## 📊 Statistics\n```\nKEEP_MANUAL\n## 📊 Statistics\nold\n')
    sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))
    assert 'KEEP_MANUAL' in path.read_text()


def test_commit_uses_same_step_count_in_metadata_and_summary(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    path.write_text('---\ndate: 2026-01-01\nsteps: 2000\n---\n# manual\n## 📊 Statistics\n🚶 步数: 2,000 steps\n## Time Entries\n')
    sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))
    metadata, body = parse_document(path.read_text())
    assert metadata['steps'] == 2000
    assert '🚶 步数: 2,000 steps' in body


def test_history_preserves_manual_step_notes(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    body = '# manual\n## 📊 Statistics\n🚶 步数: NOTE investigate sensor\n## Time Entries\n'
    path.write_text('---\ndate: 2026-01-01\n---\n' + body)
    assert sink.patch_missing_steps(DAY, 3000)
    metadata, updated_body = parse_document(path.read_text())
    assert metadata['steps'] == 3000
    assert updated_body == body


@pytest.mark.parametrize('formatted', [False, True])
@pytest.mark.parametrize('numeric', [False, True])
def test_notion_history_preserves_unmanaged_rich_text(tmp_path, monkeypatch, formatted, numeric):
    import json
    import httpx
    from scripts import patch_notion_steps_history as history
    content = 'Manual link\n' + ('🚶 步数: 2,000 steps' if numeric else '🚶 步数: NOTE inspect sensor')
    rich = [{'type': 'text', 'text': {'content': content, 'link': {'url': 'https://example.invalid/'} if formatted else None}, 'annotations': {'bold': formatted}, 'plain_text': content}]
    page = {'id': 'existing', 'properties': {'Date': {'date': {'start': DAY.isoformat()}}, 'Steps': {'number': 2000}, 'Statistics': {'rich_text': rich}}}
    writes = []
    client = httpx.Client

    def serve(request):
        if request.url.path.endswith('/query'):
            return httpx.Response(200, json={'results': [page], 'has_more': False})
        data = json.loads(request.content)['properties']
        writes.append(data)
        page['properties'].update(data)
        return httpx.Response(200, json=page)

    monkeypatch.setattr(httpx, 'Client', lambda: client(transport=httpx.MockTransport(serve)))
    steps = tmp_path / 'steps.txt'
    steps.write_text('2026-01-01,2500\n2026-01-01,3000\n2026-01-01,2700\n')
    monkeypatch.setattr('sys.argv', ['patch_notion_steps_history', str(steps), '--apply'])
    assert history.main() == 0
    assert page['properties']['Steps']['number'] == 3000
    if formatted or not numeric:
        assert 'Statistics' not in writes[0]
        assert page['properties']['Statistics']['rich_text'] == rich
    else:
        result = ''.join(item['text']['content'] for item in page['properties']['Statistics']['rich_text'])
        assert 'Manual link' in result
        assert '🚶 步数: 3,000 steps' in result


def test_ambiguous_yaml_fails_only_its_day_and_continues_other_dates(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    original = '---\nstatus: archived\nstatus: current\n---\n# manual\n'
    path.write_text(original)
    provider = SinkProvider(SinkName.OBSIDIAN, sink, ObsidianDiaryTrans(), ObsidianSyncContextSource(tmp_path), ObsidianSyncContextTrans())
    source = Mock()
    source.fetch_raw_data.return_value = []
    workflow = SyncDiaryWorkflow(SourceProvider(source, TogglSourceTransformer()), [], DefaultDiarySyncGuard(), [provider])
    next_day = date(2026, 1, 2)
    with pytest.raises(RuntimeError, match='Duplicate diary YAML key'):
        workflow._execute_sync_cycle(DAY, next_day)
    assert path.read_text() == original
    assert sink.path_resolver.get_diary_path(next_day).exists()


def test_update_refuses_to_detach_a_diary_symlink(tmp_path):
    sink = ObsidianSink(tmp_path / 'vault')
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    target = tmp_path / 'actual.md'
    target.write_text('---\nsteps: 2000\n---\n# manual\n')
    original = target.read_bytes()
    path.symlink_to(target)
    with pytest.raises(ValueError, match='symlink'):
        sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))
    assert path.is_symlink()
    assert target.read_bytes() == original


@pytest.mark.parametrize('module_name', ['scripts.patch_obsidian_steps_history', 'scripts.patch_notion_steps_history'])
def test_history_rejects_invalid_batch_before_any_apply(tmp_path, monkeypatch, module_name):
    import importlib
    module = importlib.import_module(module_name)
    steps = tmp_path / 'steps.txt'
    steps.write_text('2026-01-01,1000\n2026-01-02,-1\n')
    monkeypatch.setattr('sys.argv', [module_name, str(steps), '--apply'])
    with pytest.raises(ValueError, match='Negative steps'):
        module.main()


def test_obsidian_history_accepts_daily_shortcut_samples(tmp_path, monkeypatch):
    from scripts import patch_obsidian_steps_history as history
    from notes_sync.config.settings import get_settings

    path = ObsidianSink(get_settings().OBSIDIAN_VAULT_PATH).path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True)
    original = '---\ndate: 2026-01-01\n---\n# manual\n'
    path.write_text(original)
    samples = tmp_path / "health_data.txt"
    samples.write_text('2026-01-01,2000\n2026-01-01,3500\n2026-01-01,2500\n')

    monkeypatch.setattr('sys.argv', ['patch_obsidian_steps_history', str(samples)])
    assert history.main() == 0
    assert path.read_text() == original

    monkeypatch.setattr('sys.argv', ['patch_obsidian_steps_history', str(samples), '--apply'])
    assert history.main() == 0
    metadata, body = parse_document(path.read_text())
    assert metadata['steps'] == 3500
    assert body == "# manual\n"
