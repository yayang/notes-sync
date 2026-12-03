import json
import os
import select
import subprocess
import sys
from pathlib import Path

import pytest

from notes_sync.infrastructure.sink.obsidian.path_resolver import ObsidianPathResolver


def _environment(tmp_path, name):
    environment = dict(os.environ)
    environment.pop('NOTES_SYNC_LOCK_DIR', None)
    environment['PYTHONPATH'] = str(Path(__file__).resolve().parents[1] / 'src')
    temporary = tmp_path / name
    temporary.mkdir()
    environment['TMPDIR'] = str(temporary)
    return environment


def test_default_user_state_lock_coordinates_processes_with_different_tmpdirs(tmp_path):
    script = '''
import signal, sys
from pathlib import Path
from unittest.mock import patch
from notes_sync.core.locking import target_lock
signal.alarm(10)
with patch('pathlib.Path.home', return_value=Path(sys.argv[1])):
    try:
        with target_lock('same-business-date', timeout=0.15):
            print('acquired', flush=True)
            if sys.argv[2] == 'hold': sys.stdin.read(1)
    except TimeoutError:
        print('blocked', flush=True)
'''
    home = tmp_path / 'same-user-state'
    holder = subprocess.Popen([sys.executable, '-c', script, str(home), 'hold'], env=_environment(tmp_path, 'temp-a'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([holder.stdout], [], [], 8)[0]
        assert holder.stdout.readline().strip() == 'acquired'
        contender = subprocess.run([sys.executable, '-c', script, str(home), 'try'], env=_environment(tmp_path, 'temp-b'), capture_output=True, text=True, timeout=8)
        assert contender.returncode == 0, contender.stderr
        assert contender.stdout.strip() == 'blocked'
    finally:
        holder.communicate('x', timeout=8)


def test_other_process_rotation_does_not_strand_new_logs_in_archive(tmp_path):
    script = '''
import logging, signal, sys
from notes_sync.core.logger import setup_logging
from notes_sync.config.settings import LogConfig
signal.alarm(10)
setup_logging(LogConfig(file_path=sys.argv[1], max_bytes=50, backup_count=3))
if sys.argv[2] == 'hold':
    logging.info('before')
    print('ready', flush=True)
    sys.stdin.read(1)
    logging.info('LAST-HOLDER-MARKER')
else:
    logging.info('ROTATE-' + 'x'*70)
'''
    environment = dict(os.environ)
    environment['PYTHONPATH'] = str(Path(__file__).resolve().parents[1] / 'src')
    log = tmp_path / 'shared.log'
    holder = subprocess.Popen([sys.executable, '-c', script, str(log), 'hold'], env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert select.select([holder.stdout], [], [], 8)[0]
        assert holder.stdout.readline().strip() == 'ready'
        other = subprocess.run([sys.executable, '-c', script, str(log), 'rotate'], env=environment, capture_output=True, text=True, timeout=8)
        assert other.returncode == 0, other.stderr
    finally:
        holder.communicate('x', timeout=8)
    assert holder.returncode == 0
    assert 'LAST-HOLDER-MARKER' in log.read_text()


@pytest.mark.parametrize("overlap", ["database", "journal_symlink", "month_symlink", "vault_case"])
def test_overlapping_cli_runs_serialize_source_reads_and_writes(tmp_path, overlap):
    from datetime import date

    script = """
import json
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx

from notes_sync.cli import app
from notes_sync.core.locking import target_lock
from notes_sync.infrastructure.sources.toggl.mock_source import TogglMockSource

role, config, notion_path = sys.argv[1:]
notion_file = Path(notion_path)
original_fetch = TogglMockSource._do_fetch
client = httpx.Client

def fetch(source, start, end):
    rows = original_fetch(source, start, end)
    for row in rows:
        row["description"] = f"{role}-snapshot"
    print("source-read", flush=True)
    if role == "old":
        sys.stdin.read(1)
    return rows

def notion(request):
    page = json.loads(notion_file.read_text()) if notion_file.exists() else None
    if request.method == "GET":
        return httpx.Response(200, json={"properties": {"Status": {"type": "select"}}})
    if request.url.path.endswith("/query"):
        return httpx.Response(200, json={"results": [page] if page else [], "has_more": False})
    if page is None:
        page = {"id": "one-page", "properties": {}}
    page["properties"].update(json.loads(request.content)["properties"])
    notion_file.write_text(json.dumps(page))
    return httpx.Response(200, json=page)

def weather(url, **kwargs):
    return httpx.Response(200, json={}, request=httpx.Request("GET", url))

with patch.object(TogglMockSource, "_do_fetch", fetch), \\
     patch("httpx.Client", lambda: client(transport=httpx.MockTransport(notion))), \\
     patch("httpx.get", weather), \\
     patch("notes_sync.main.target_lock", lambda key: target_lock(key, timeout=0.2)):
    app(["run", "--config", config])
"""

    def command(role, config):
        return [sys.executable, "-c", script, role, str(config), str(notion)]

    env = _environment(tmp_path, "tmp")
    env["NOTES_SYNC_LOCK_DIR"] = str(tmp_path / "locks")
    notion = tmp_path / "notion.json"
    day = date.today()
    old_vault, new_vault = tmp_path / "old", tmp_path / "new"
    if overlap == "journal_symlink":
        journal = tmp_path / "shared-journal"
        journal.mkdir()
        for vault in (old_vault, new_vault):
            vault.mkdir()
            (vault / "70_Journal").symlink_to(journal, target_is_directory=True)
    if overlap == "month_symlink":
        month = tmp_path / "shared-month"
        month.mkdir()
        for vault in (old_vault, new_vault):
            year = vault / "70_Journal" / str(day.year)
            year.mkdir(parents=True)
            (year / f"{day.month:02d}").symlink_to(month, target_is_directory=True)
    if overlap == "vault_case":
        old_vault, new_vault = tmp_path / "SharedVault", tmp_path / "sharedvault"
        old_vault.mkdir()
        if not new_vault.exists():
            pytest.skip("The test volume is case-sensitive")

    new_database = "SAMEDB" if overlap == "database" else "diff-db"
    configs = []
    for role, database, vault in (
        ("old", "same-db", old_vault),
        ("new", new_database, new_vault),
    ):
        config = tmp_path / f"{role}.json"
        config.write_text(json.dumps({
            "USE_MOCK_SOURCE": True,
            "NOTION_DATABASE_ID": database,
            "OBSIDIAN_VAULT_PATH": str(vault),
            "EARLIEST_SYNC_DATE": day.isoformat(),
        }))
        configs.append(config)

    with subprocess.Popen(
        command("old", configs[0]), env=env, cwd=tmp_path,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as holder:
        try:
            assert holder.stdout is not None
            assert select.select([holder.stdout], [], [], 8)[0]
            assert holder.stdout.readline().strip() == "source-read"
            blocked = subprocess.run(
                command("new", configs[1]), env=env, cwd=tmp_path,
                capture_output=True, text=True, timeout=8,
            )
            assert blocked.returncode == 1, blocked.stderr
            assert "source-read" not in blocked.stdout
            assert not notion.exists()
        finally:
            holder_stdout, holder_stderr = holder.communicate("x", timeout=8)
        assert holder.returncode == 0, holder_stdout + holder_stderr

    newer = subprocess.run(
        command("new", configs[1]), env=env, cwd=tmp_path,
        capture_output=True, text=True, timeout=8,
    )
    assert newer.returncode == 0, newer.stderr
    timeline = json.loads(notion.read_text())["properties"]["Time Entries"]["rich_text"]
    assert "new-snapshot" in timeline[0]["text"]["content"]
    assert "old-snapshot" not in timeline[0]["text"]["content"]
    diary = ObsidianPathResolver(new_vault).get_diary_path(day)
    assert "new-snapshot" in diary.read_text()


def test_month_directory_scope_includes_both_window_edges(tmp_path):
    from datetime import date

    paths = ObsidianPathResolver(tmp_path).iter_month_paths(date(2025, 12, 31), date(2026, 2, 1))
    assert [path.relative_to(tmp_path).as_posix() for path in paths] == [
        "70_Journal/2025/12",
        "70_Journal/2026/01",
        "70_Journal/2026/02",
    ]
