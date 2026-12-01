import os
import select
import subprocess
import sys
from pathlib import Path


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
