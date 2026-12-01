import importlib.util
import os
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from notes_sync.infrastructure.sink.obsidian.document import parse_document
from notes_sync.infrastructure.sink.obsidian.sink import ObsidianSink
from notes_sync.infrastructure.sink.obsidian.sink_trans import ObsidianDiaryTrans
from notes_sync.infrastructure.sink.obsidian.sync_context_trans import ObsidianSyncContextTrans
from notes_sync.models.models import Diary, DiaryReport, DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

DAY = date(2026, 1, 1)


def generated(steps=None):
    diary = Diary(date=datetime.combine(DAY, datetime.min.time()), report=DiaryReport(steps=steps))
    return ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))


def existing(sink, content):
    path = sink.path_resolver.get_diary_path(DAY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def update(sink, content):
    # Deliberately bypass the caller's guard: final protection must still hold.
    sink.sink_data(DAY, content, DiarySyncContext(), SyncDecision(action=SyncAction.UPDATE))


@pytest.mark.parametrize("steps", [None, 1000, 2000, 3000])
def test_latest_steps_never_decrease_without_caller_guard(tmp_path, steps):
    sink = ObsidianSink(tmp_path)
    path = existing(sink, '---\ndate: 2026-01-01\nsteps: 2000\ntags: [manual]\n---\n# manual\n')
    update(sink, generated(steps))
    metadata, body = parse_document(path.read_text())
    assert metadata['steps'] == max(steps or 0, 2000)
    assert metadata['tags'] == ['manual']
    assert '# manual' in body


def test_latest_archived_state_survives_stale_context(tmp_path):
    sink = ObsidianSink(tmp_path)
    original = '---\naliases: ["plan --- draft"]\nstatus: archived\nsteps: 2000\n---\n# manual\n'
    path = existing(sink, original)
    update(sink, generated(3000))
    assert path.read_text() == original
    context = ObsidianSyncContextTrans().to_context([
        {'date': DAY, 'file_path': str(path), 'content': original}
    ])[DAY]
    assert context.status == 'archived'


@pytest.mark.parametrize("frontmatter", ['- sequence\n', 'status: [archived\n', 'steps: true\n'])
def test_malformed_target_fails_closed(tmp_path, frontmatter):
    sink = ObsidianSink(tmp_path)
    original = f'---\n{frontmatter}---\n# manual\n'
    path = existing(sink, original)
    with pytest.raises(ValueError):
        update(sink, generated(3000))
    assert path.read_text() == original


def test_create_preserves_concurrent_file_regardless_of_stale_context(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = existing(sink, '---\nstatus: archived\n---\nuser-created\n')
    original = path.read_bytes()
    sink.sink_data(DAY, generated(1000), DiarySyncContext(), SyncDecision(action=SyncAction.CREATE))
    assert path.read_bytes() == original


def test_create_publish_does_not_clobber_file_created_after_check(tmp_path, monkeypatch):
    sink = ObsidianSink(tmp_path)
    path = sink.path_resolver.get_diary_path(DAY)
    real_link = os.link

    def create_before_publish(source, target):
        Path(target).write_text('concurrently created', encoding='utf-8')
        return real_link(source, target)

    monkeypatch.setattr('notes_sync.infrastructure.sink.obsidian.sink.os.link', create_before_publish)
    sink.sink_data(DAY, generated(), DiarySyncContext(), SyncDecision(action=SyncAction.CREATE))
    assert path.read_text() == 'concurrently created'
    assert list(path.parent.glob('*.tmp')) == []


def test_update_does_not_turn_missing_target_into_creation(tmp_path):
    sink = ObsidianSink(tmp_path)
    with pytest.raises(FileNotFoundError):
        update(sink, generated(1000))
    assert not sink.path_resolver.get_diary_path(DAY).exists()


def test_empty_generated_timeline_cannot_clear_existing_entries(tmp_path):
    sink = ObsidianSink(tmp_path)
    original = (
        '---\nsteps: 2000\n---\nmanual\n'
        '## 📊 Statistics\nold statistics\n'
        '## Time Entries\n- 09:00–10:00: work\n'
    )
    path = existing(sink, original)
    update(sink, generated(3000))
    assert path.read_text() == original


@pytest.mark.parametrize('action', [SyncAction.CREATE, SyncAction.UPDATE])
def test_dry_run_has_no_vault_writes(tmp_path, action):
    sink = ObsidianSink(tmp_path, dry_run=True)
    path = sink.path_resolver.get_diary_path(DAY)
    if action == SyncAction.UPDATE:
        existing(sink, '---\nsteps: 2000\n---\nmanual\n')
    before = path.read_bytes() if path.exists() else None
    sink.sink_data(DAY, generated(3000), DiarySyncContext(), SyncDecision(action=action))
    assert (path.read_bytes() if path.exists() else None) == before
    assert list(tmp_path.rglob('*.tmp')) == []


def test_statistics_reference_and_fenced_example_preserve_manual_records(tmp_path):
    sink = ObsidianSink(tmp_path)
    manual = '# diary\n\n## 📝 记录\nText mentions ## 📊 Statistics here.\nkeep me\n```md\n## 📊 Statistics\nexample\n```\nkeep me too\n'
    path = existing(sink, '---\nstatus: current\n---\n' + manual + '\n## 📊 Statistics\nold stats\n')
    update(sink, generated())
    _, body = parse_document(path.read_text())
    assert body.startswith(manual)
    assert 'old stats' not in body


def test_failed_temporary_write_preserves_original_and_cleans_up(tmp_path, monkeypatch):
    sink = ObsidianSink(tmp_path)
    path = existing(sink, '---\nsteps: 2000\n---\nmanual\n')
    original = path.read_bytes()

    def fail(_descriptor):
        raise OSError('disk full')

    monkeypatch.setattr('notes_sync.infrastructure.sink.obsidian.sink.os.fsync', fail)
    with pytest.raises(OSError, match='disk full'):
        update(sink, generated(3000))
    assert path.read_bytes() == original
    assert list(path.parent.glob('*.tmp')) == []


def test_noncooperating_editor_change_is_not_replaced(tmp_path, monkeypatch):
    sink = ObsidianSink(tmp_path)
    path = existing(sink, '---\nsteps: 2000\n---\nmanual\n')
    real_fsync = os.fsync
    concurrent = '---\nstatus: archived\n---\nuser edit\n'

    def change_before_commit(descriptor):
        real_fsync(descriptor)
        path.write_text(concurrent, encoding='utf-8')

    monkeypatch.setattr('notes_sync.infrastructure.sink.obsidian.sink.os.fsync', change_before_commit)
    with pytest.raises(RuntimeError, match='changed before commit'):
        update(sink, generated(3000))
    assert path.read_text() == concurrent


@pytest.mark.parametrize('body', ['"steps": 5500\n', 'metadata:\n  linger_minutes: 12\n  note: keep\n'])
def test_history_script_respects_top_level_yaml_and_preserves_body(tmp_path, monkeypatch, body):
    script_path = Path(__file__).resolve().parents[5] / 'scripts/patch_obsidian_steps_history.py'
    spec = importlib.util.spec_from_file_location('obsidian_history', script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'get_settings', lambda: SimpleNamespace(OBSIDIAN_VAULT_PATH=tmp_path))
    sink = ObsidianSink(tmp_path)
    original = f'---\ndate: 2026-01-01\n{body}---\nmanual body\n'
    path = existing(sink, original)
    data_file = tmp_path / 'steps.txt'
    data_file.write_text('2026-01-01,1000\n')
    monkeypatch.setattr(sys, 'argv', [str(script_path), str(data_file), '--apply'])
    assert module.main() == 0
    metadata, final_body = parse_document(path.read_text())
    assert metadata['steps'] == (5500 if body.startswith('"steps"') else 1000)
    assert final_body == 'manual body\n'
    if 'metadata' in body:
        assert metadata['metadata'] == {'linger_minutes': 12, 'note': 'keep'}
    else:
        assert path.read_text() == original


@pytest.mark.parametrize('dry_run', [False, True])
def test_history_patch_preserves_archived_and_missing_counts(tmp_path, dry_run):
    sink = ObsidianSink(tmp_path, dry_run=dry_run)
    path = existing(sink, '---\nstatus: archived\n---\nmanual\n')
    before = path.read_bytes()
    assert not sink.patch_missing_steps(DAY, 1000)
    assert path.read_bytes() == before


def test_history_preview_does_not_write(tmp_path):
    sink = ObsidianSink(tmp_path, dry_run=True)
    path = existing(sink, '---\nmetadata:\n  keep: true\n---\nmanual\n')
    before = path.read_bytes()
    assert sink.patch_missing_steps(DAY, 1000)
    assert path.read_bytes() == before
