import importlib.util
import os
import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from markdown_it import MarkdownIt

from notes_sync.core.guard import DefaultDiarySyncGuard
from notes_sync.infrastructure.sink.obsidian.document import GENERATED_END, GENERATED_START, parse_document
from notes_sync.infrastructure.sink.obsidian.sink import ObsidianSink
from notes_sync.infrastructure.sink.obsidian.sink_trans import ObsidianDiaryTrans
from notes_sync.infrastructure.sink.obsidian.sync_context_trans import ObsidianSyncContextTrans
from notes_sync.models.models import Diary, DiaryReport, DiarySyncContext, TimeEntry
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


@pytest.mark.parametrize('indent', [' ', '  ', '   '])
def test_indented_root_timeline_preserves_existing_entries(tmp_path, indent):
    sink = ObsidianSink(tmp_path)
    original = (
        '---\nsteps: 2000\n---\n# Manual\n\n## 📊 Statistics\nold statistics\n\n'
        f'{indent}## Time Entries ##\n- 08:00-09:00: keep this entry\n'
    )
    path = existing(sink, original)
    context = ObsidianSyncContextTrans().to_context([
        {'date': DAY, 'file_path': str(path), 'content': original},
    ])[DAY]
    diary = Diary(date=datetime(2026, 1, 1))
    assert context.has_time_entries
    assert DefaultDiarySyncGuard().evaluate(diary, context).action == SyncAction.SKIP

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
    path = existing(
        sink, '---\nstatus: current\n---\n' + manual + '\n## 📊 Statistics\n🎯 专注(1.0h)\n',
    )
    update(sink, generated())
    _, body = parse_document(path.read_text())
    assert body.startswith(manual)
    assert '🎯 专注(1.0h)' not in body


@pytest.mark.parametrize('tail_heading', ['## 附注\n', '附注\n----\n'])
def test_legacy_nested_headings_preserve_manual_prefix_and_suffix_on_repeated_updates(tmp_path, tail_heading):
    sink = ObsidianSink(tmp_path)
    before = (
        '# diary\n\n## 📝 记录\n- 示例\n  ## 📊 Statistics\n  nested statistics\n'
        '  ## Time Entries\n  nested timeline\n\n## 🔍 复盘\n手工复盘\n\n'
    )
    tail = f'{tail_heading}手工尾注\n'
    original = (
        '---\nstatus: current\n---\n' + before
        + '## 📊 Statistics\n🎯 专注(1.0h)\n\n## Time Entries\n- 09:00–10:00: old task\n\n' + tail
    )
    path = existing(sink, original)
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 11), content='new task')],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))
    for _ in range(2):
        update(sink, content)
        _, body = parse_document(path.read_text())
        assert body.startswith(before + GENERATED_START)
        assert body.endswith(GENERATED_END + '\n\n' + tail)
        assert body.count(GENERATED_START) == 1
        assert '🎯 专注(1.0h)' not in body and 'old task' not in body
        assert 'new task' in body


def test_legacy_time_entries_preserve_untitled_trailing_blocks(tmp_path):
    sink = ObsidianSink(tmp_path)
    tail = '\n\n这一段是我写的自由复盘。\n\n- 明天跟进\n'
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n🎯 专注(1.0h)\n\n'
        '## Time Entries\n- 08:00-09:00: original\n' + tail,
    )
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 10), content='updated task')],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))
    for _ in range(2):
        update(sink, content)
        _, body = parse_document(path.read_text())
        assert 'original' not in body and 'updated task' in body
        assert body.endswith(GENERATED_END + '\n' + tail)


def test_legacy_empty_time_entries_preserve_separate_untitled_paragraph(tmp_path):
    sink = ObsidianSink(tmp_path)
    tail = '\n这一段是我写的自由复盘。\n'
    original = '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n🎯 专注(1.0h)\n\n## Time Entries\n' + tail
    path = existing(sink, original)
    context = ObsidianSyncContextTrans().to_context([
        {'date': DAY, 'file_path': str(path), 'content': original},
    ])[DAY]
    assert context.error is None and not context.has_time_entries
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 10), content='new task')],
    )
    update(sink, ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE)))
    _, body = parse_document(path.read_text())
    assert 'new task' in body
    assert body.endswith(GENERATED_END + '\n' + tail)


def test_marked_update_refuses_opaque_legacy_timeline(tmp_path):
    sink = ObsidianSink(tmp_path)
    original = (
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\nold\n\n'
        '## Time Entries\n这一段可能是手记。\n'
    )
    path = existing(sink, original)
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 10), content='new task')],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))

    with pytest.raises(ValueError, match='Cannot identify generated time entries'):
        update(sink, content)

    assert path.read_text() == original


@pytest.mark.parametrize("manual", [
    "> 手记：发布暂缓，明天确认。\n> 继续保留这一行。\n",
    "这一段是我写的统计旁注。\n",
    "```text\n手写示例\n```\n",
])
def test_legacy_statistics_preserve_independent_manual_blocks(tmp_path, manual):
    sink = ObsidianSink(tmp_path)
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n'
        '🎯 专注(1.0h): Develop(1.0h)\n\n' + manual +
        '\n## Time Entries\n- 09:00-10:00: old task\n',
    )
    diary = Diary(
        date=datetime(2026, 1, 1),
        report=DiaryReport(summary='🎯 专注(2.0h): Develop(2.0h)'),
        time_entries=[TimeEntry(
            start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 11),
            content='new task',
        )],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))
    for _ in range(2):
        update(sink, content)
        body = path.read_text()
        assert body.count(manual) == 1
        assert body.index(manual) > body.index(GENERATED_END)
        assert '🎯 专注(1.0h)' not in body and '🎯 专注(2.0h)' in body
        assert 'old task' not in body and 'new task' in body


@pytest.mark.parametrize("old_summary", [
    "",
    "🎯 专注(1.0h): Develop(1.0h)\n"
    "🌙 昨晚就寝(00:30): on_time\n"
    "☀️ 今日起床(N/A): N/A\n"
    "🛌 赖床分钟: 10 min\n",
])
def test_legacy_statistics_preserve_adjacent_unknown_prose(tmp_path, old_summary):
    sink = ObsidianSink(tmp_path)
    manual = '记得和家人确认行程。  \r\n手记第二行。\r\n'
    old_steps = '🚶 步数: 1,000 steps\n' if old_summary else ''
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n'
        + old_summary + manual + old_steps + '\n## Time Entries\n',
    )
    for _ in range(2):
        update(sink, generated(2000))
        document = path.read_bytes()
        assert document.split(GENERATED_END.encode())[1].count(manual.encode()) == 1
        assert '🚶 步数: 2,000 steps'.encode() in document
        if old_summary:
            assert all(line.encode() not in document for line in (old_summary + old_steps).splitlines())


def test_legacy_statistics_preserve_hand_note_appended_to_breakdown(tmp_path):
    sink = ObsidianSink(tmp_path)
    generated_line = "🎯 专注(2.0h): Develop(1.5h), 🎓 学习,体系化(0.5h)\n"
    annotated_line = "🎯 专注(1.0h): Develop(1.0h)  (手写：这段工时需和发布记录对账)\r\n"
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n'
        + generated_line + annotated_line + '\n## Time Entries\n',
    )

    for _ in range(2):
        update(sink, generated(2000))
        document = path.read_bytes()
        assert generated_line.encode() not in document
        assert document.split(GENERATED_END.encode())[1].count(annotated_line.encode()) == 1
        assert '🚶 步数: 2,000 steps'.encode() in document


def test_legacy_statistics_steps_maintenance_preserves_manual_block_bytes(tmp_path):
    sink = ObsidianSink(tmp_path)
    manual = '\r\n> 手写旁注。  \r\n> 保留这个换行。\r\n\r\n'
    path = existing(
        sink,
        '---\r\nstatus: current\r\n---\r\n# diary\r\n\r\n## 📊 Statistics\r\n'
        '🚶 步数: 100 steps\r\n' + manual + '## Time Entries\r\n- 09:00-10:00: work\r\n',
    )

    assert sink.patch_missing_steps(DAY, 3000)

    updated = path.read_bytes()
    assert '🚶 步数: 3,000 steps'.encode() in updated
    assert manual.encode() in updated


@pytest.mark.parametrize("continuation", [
    "Document API",
    "\nDocument API",
    "- Document API",
    "  - Document API",
    "  - 11:00-12:00: handwritten nested item",
    "\n* Document API\n",
    "\n+ Document API\n",
    "\n1. Document API\n",
])
def test_old_transformer_multiline_time_description_can_be_migrated(tmp_path, continuation):
    sink = ObsidianSink(tmp_path)
    legacy_description = f'Plan sprint\n{continuation}'
    manual = '  这一行也可能是手写笔记。  \n'
    original = (
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n'
        '🎯 专注(2.0h): Develop(2.0h)\n\n## Time Entries\n'
        f'- 09:00-10:00: {legacy_description}\n'
        f'- 10:00-11:00: Another task\n{manual}'
    )
    path = existing(sink, original)
    context = ObsidianSyncContextTrans().to_context([
        {'date': DAY, 'file_path': str(path), 'content': original},
    ])[DAY]
    assert context.error is None and context.has_time_entries
    update(sink, generated())
    assert path.read_text() == original

    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(
            start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 11),
            content=legacy_description,
        )],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision(action=SyncAction.UPDATE))
    for _ in range(2):
        update(sink, content)
        body = path.read_text()
        generated_body, notes = body.split(GENERATED_END)
        expected_description = " ".join(legacy_description.splitlines())
        assert f'- 09:00-11:00: {expected_description}\n' in generated_body
        assert 'Another task' not in body
        assert notes.count(f'\n{continuation}\n') == 1
        assert notes.count(manual) == 1


@pytest.mark.parametrize(("marker", "task_indent", "child_indent", "code_indent", "lifted_indent"), [
    ("- ", "    ", "      ", "      ", "  "),
    ("- ", "\t", "\t  ", "\t  ", "  "),
    (" -  ", "\t", "\t  ", "\t\t", ""),
    ("-\t", "\t", "\t  ", "\t\t", ""),
])
def test_legacy_time_migration_preserves_nested_markdown_blocks(
    tmp_path, marker, task_indent, child_indent, code_indent, lifted_indent,
):
    sink = ObsidianSink(tmp_path)
    tail = '手写尾注\r\n\r\n    root code\r\n'
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n🎯 专注(1.0h)\n\n'
        '## Time Entries\n'
        f'{marker}09:00-10:00: old row\r\n\r\n'
        f'{code_indent}detached code\r\n\r\n'
        f'{task_indent}- [ ] checklist\r\n'
        f'{child_indent}- [x] subtask\n'
        '- 10:00-11:00: next old row\n\n' + tail,
    )
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(
            start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 11),
            content='new row',
        )],
    )
    parser = MarkdownIt("commonmark", {"tasklists": True})
    original_tokens = parser.parse(parse_document(path.read_bytes().decode())[1])
    assert any(token.type == "code_block" and token.level == 2 for token in original_tokens)
    assert [token.level for token in original_tokens if "checked" in token.meta] == [3, 5]

    migrated = None
    for _ in range(2):
        original = path.read_bytes().decode()
        context = ObsidianSyncContextTrans().to_context([
            {'date': DAY, 'file_path': str(path), 'content': original},
        ])[DAY]
        assert context.error is None and context.has_time_entries
        decision = DefaultDiarySyncGuard().evaluate(diary, context)
        sink.sink_data(DAY, ObsidianDiaryTrans().transform(diary, decision), context, decision)
        result = path.read_bytes()

        if migrated is not None:
            assert result == migrated
        migrated = result
        _, body = parse_document(result.decode())
        generated_body, notes = body.split(GENERATED_END)
        assert '- 09:00-11:00: new row\n' in generated_body
        assert 'old row' not in body
        assert notes.endswith(tail)
        assert f'{lifted_indent}- [ ] checklist\r\n{lifted_indent}  - [x] subtask\n' in notes
        tokens = parser.parse(notes)
        assert [
            (token.level, token.meta["checked"]) for token in tokens if "checked" in token.meta
        ] == [(1, False), (3, True)]
        assert [token.content for token in tokens if token.type == "code_block"] == [
            "detached code\n", "root code\n",
        ]


def _migrate_legacy_continuation_twice(tmp_path, continuation):
    sink = ObsidianSink(tmp_path)
    path = existing(
        sink,
        '---\nstatus: current\n---\n# diary\n\n## 📊 Statistics\n🎯 专注(1.0h)\n\n'
        '## Time Entries\n- 09:00-10:00: old row\r\n' + continuation +
        '\r\n## 手写尾注\r\n要保留这部分。\r\n',
    )
    original = parse_document(path.read_bytes().decode())[1]
    diary = Diary(
        date=datetime(2026, 1, 1),
        time_entries=[TimeEntry(
            start=datetime(2026, 1, 1, 9), end=datetime(2026, 1, 1, 11),
            content='new row',
        )],
    )
    migrated = None
    for _ in range(2):
        context = ObsidianSyncContextTrans().to_context([
            {'date': DAY, 'file_path': str(path), 'content': path.read_bytes().decode()},
        ])[DAY]
        assert context.error is None and context.has_time_entries
        decision = DefaultDiarySyncGuard().evaluate(diary, context)
        sink.sink_data(DAY, ObsidianDiaryTrans().transform(diary, decision), context, decision)
        result = path.read_bytes()
        if migrated is not None:
            assert result == migrated
        migrated = result
    _, body = parse_document(path.read_bytes().decode())
    assert '- 09:00-11:00: new row\n' in body
    assert 'old row' not in body
    assert body.endswith('## 手写尾注\r\n要保留这部分。\r\n')
    return original, body


@pytest.mark.parametrize("marker", [GENERATED_START, GENERATED_END])
@pytest.mark.parametrize("indent", ["  ", "    "])
def test_legacy_migration_does_not_promote_nested_marker(tmp_path, marker, indent):
    nested = f'{indent}{marker}\r\n{indent}- [ ] keep this task\r\n'
    original, body = _migrate_legacy_continuation_twice(tmp_path, nested)
    parser = MarkdownIt("commonmark", {"tasklists": True})
    assert [
        token.level for token in parser.parse(original)
        if token.type == "html_block" and token.content.strip() == marker
    ] == [2]
    tokens = parser.parse(body)
    assert [
        token.content.strip() for token in tokens if token.type == "html_block" and token.level == 0
    ] == [GENERATED_START, GENERATED_END]
    assert any(
        token.type == "html_block" and token.level > 0 and token.content.strip() == marker
        for token in tokens
    )
    assert any(token.meta.get("checked") is False for token in tokens)
    assert f'>   {marker}\r\n' in body


@pytest.mark.parametrize("opening", ["~~~text", "<!-- comment", "%% obsidian comment"])
def test_legacy_migration_contains_implicitly_closed_markup(tmp_path, opening):
    continuation = f'    {opening}\r\n    nested body\r\n'
    original, body = _migrate_legacy_continuation_twice(tmp_path, continuation)
    parser = MarkdownIt("commonmark")
    assert '<h2>手写尾注</h2>' in parser.render(body)
    assert f'>   {opening}\r\n>   nested body\r\n> \r\n' in body
    if opening == "~~~text":
        old_fence = next(token for token in parser.parse(original) if token.type == "fence")
        new_fence = next(token for token in parser.parse(body) if token.type == "fence")
        assert old_fence.content == new_fence.content == "nested body\n\n"


def test_legacy_migration_preserves_fence_blank_and_literal_marker(tmp_path):
    continuation = (
        f'    ~~~text\r\n    {GENERATED_END}\r\n    \r\n    next line\n    ~~~\r\n'
    )
    original, body = _migrate_legacy_continuation_twice(tmp_path, continuation)
    parser = MarkdownIt("commonmark")
    old_fence = next(token for token in parser.parse(original) if token.type == "fence")
    new_fence = next(token for token in parser.parse(body) if token.type == "fence")
    assert new_fence.level == 0
    assert old_fence.content == new_fence.content == f'{GENERATED_END}\n\nnext line\n'


def test_legacy_migration_ignores_dividers_inside_list_and_fence(tmp_path):
    continuation = (
        '    ***\r\n    ~~~text\r\n    ___\r\n    ~~~\r\n'
        '\r\n- 10:00-11:00: obsolete entry\r\n'
    )
    original, body = _migrate_legacy_continuation_twice(tmp_path, continuation)
    parser = MarkdownIt("commonmark")
    assert [token.level for token in parser.parse(original) if token.type == "hr"] == [2]
    assert 'obsolete entry' not in body
    tail = body.split(GENERATED_END)[1]
    assert '  ***\r\n' in tail
    assert next(token.content for token in parser.parse(tail) if token.type == "fence") == "___\n"


@pytest.mark.parametrize('invalid', [
    '## 📊 Statistics\nfirst\n## 📊 Statistics\nsecond\n',
    f'{GENERATED_START}\n## 📊 Statistics\nmissing end marker\n',
    '## 📊 Statistics\nold\n## Manual middle\nkeep\n## Time Entries\nold entries\n',
    '## Time Entries\n- 08:00-09:00: first\n## Time Entries\n- 09:00-10:00: second\n\n***\n',
    '## Time Entries\n- 08:00-09:00: first\n\n~~~text\n***\n- 18:00-19:00: code\n',
    '## Time Entries\nhandwritten preface\n\n- 08:00-09:00: generated\n',
])
def test_ambiguous_generated_sections_fail_closed_for_only_their_date(tmp_path, invalid):
    sink = ObsidianSink(tmp_path)
    original = '---\nstatus: current\n---\n# diary\n' + invalid
    path = existing(sink, original)
    day_two = date(2026, 1, 2)
    contexts = ObsidianSyncContextTrans().to_context([
        {'date': DAY, 'file_path': str(path), 'content': original},
        {'date': day_two, 'file_path': '/isolated/2026-01-02.md', 'content': '---\nsteps: 2000\n---\nmanual'},
    ])
    assert contexts[DAY].error is not None
    assert contexts[day_two].error is None and contexts[day_two].steps == 2000
    with pytest.raises(ValueError, match='generated'):
        update(sink, generated(3000))
    assert path.read_text() == original


def test_source_text_cannot_add_markers_or_headings_to_generated_region(tmp_path):
    sink = ObsidianSink(tmp_path)
    diary = Diary(
        date=datetime(2026, 1, 1),
        report=DiaryReport(summary=f'Summary\n## Time Entries\n{GENERATED_START}\n  ```md\n<pre>'),
        time_entries=[
            TimeEntry(
                start=datetime(2026, 1, 1, 9),
                end=datetime(2026, 1, 1, 10),
                content=f'task\n{GENERATED_END}\n%%\n## 📊 Statistics',
            ),
        ],
    )
    content = ObsidianDiaryTrans().transform(diary, SyncDecision())
    sink.sink_data(DAY, content, DiarySyncContext(), SyncDecision(action=SyncAction.CREATE))
    path = sink.path_resolver.get_diary_path(DAY)
    tail = '\n## 自由内容\n手写正文\n'
    path.write_text(path.read_text() + tail)
    update(sink, content)
    _, body = parse_document(path.read_text())
    assert body.count(GENERATED_START) == body.count(GENERATED_END) == 1
    assert body.endswith(tail)
    assert 'task &lt;!-- notes-sync:generated:end -->' in body


def test_marked_empty_timeline_ignores_trailing_manual_content(tmp_path):
    sink = ObsidianSink(tmp_path)
    path = existing(sink, generated(1000) + '\n## 尾注\n旧日记手写部分\n')
    update(sink, generated(3000))
    metadata, body = parse_document(path.read_text())
    assert metadata['steps'] == 3000
    assert body.endswith('\n## 尾注\n旧日记手写部分\n')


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
