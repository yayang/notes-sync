import io
import logging
from logging.handlers import RotatingFileHandler

import pytest

from notes_sync.config.settings import LogConfig
from notes_sync.core.logger import setup_logging, validate_log_path


class _FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _FakePipe(io.StringIO):
    def isatty(self) -> bool:
        return False


def test_setup_logging_adds_console_handler_for_tty(tmp_path, monkeypatch):
    """TTY sessions should log to both file and console."""
    monkeypatch.setattr("sys.stdout", _FakeTty())
    config = LogConfig(file_path=str(tmp_path / "tty.log"))

    setup_logging(config)

    handlers = logging.getLogger().handlers
    assert any(type(handler) is logging.StreamHandler for handler in handlers)
    assert any(
        isinstance(handler, RotatingFileHandler) for handler in handlers
    )


def test_setup_logging_skips_console_handler_for_non_tty(tmp_path, monkeypatch):
    """Non-interactive sessions should avoid console/file double writes."""
    monkeypatch.setattr("sys.stdout", _FakePipe())
    config = LogConfig(file_path=str(tmp_path / "notes_sync.log"))

    setup_logging(config)

    handlers = logging.getLogger().handlers
    assert len(handlers) == 1
    assert isinstance(handlers[0], RotatingFileHandler)


def test_setup_logging_rejects_directory_without_replacing_handlers(tmp_path):
    original_handlers = logging.getLogger().handlers.copy()

    with pytest.raises(ValueError, match="Log path must be a regular file"):
        setup_logging(LogConfig(file_path=str(tmp_path)))

    assert logging.getLogger().handlers == original_handlers


def test_validate_log_path_accepts_creatable_symlink_target_without_writing(tmp_path):
    destination = tmp_path / "pending.log"
    alias = tmp_path / "alias.log"
    alias.symlink_to(destination)

    assert validate_log_path(str(alias)) == alias
    assert alias.is_symlink()
    assert not destination.exists()
