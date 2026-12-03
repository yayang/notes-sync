import logging
import os
import stat
import sys
from pathlib import Path
from logging.handlers import RotatingFileHandler
from typing import TextIO

from notes_sync.config.settings import LogConfig
from notes_sync.core.locking import target_lock


class ProcessSafeRotatingFileHandler(RotatingFileHandler):
    """Serialize rotation and reopen the current file after another process rotates."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with target_lock(f"log:{Path(self.baseFilename).resolve()}"):
                if self.stream is not None:
                    self.stream.close()
                    self.stream = None
                super().emit(record)
        except Exception:
            self.handleError(record)


def validate_log_path(file_path: str) -> Path:
    """Check a log destination without opening the file or creating directories."""
    path = Path(os.path.abspath(file_path))
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        # Opening can create the target of a leaf symlink. Logging only creates
        # parents in the configured path, so the target directory must exist.
        parents = (path.resolve().parent,) if path.is_symlink() else path.parents
    else:
        if not stat.S_ISREG(mode):
            raise ValueError(f"Log path must be a regular file: {path}")
        if not os.access(path, os.W_OK):
            raise PermissionError(f"Log file is not writable: {path}")
        return path

    for parent in parents:
        try:
            mode = parent.stat().st_mode
        except FileNotFoundError:
            if parent.is_symlink():
                raise ValueError(f"Log directory is a broken symlink: {parent}")
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Log parent must be a directory: {parent}")
        if not os.access(parent, os.W_OK | os.X_OK):
            raise PermissionError(f"Log parent directory is not writable: {parent}")
        return path
    raise FileNotFoundError(f"No existing directory for log path: {path}")


def setup_logging(config: LogConfig) -> None:
    """配置日志: 控制台输出 + 文件轮转"""
    path = validate_log_path(config.file_path)
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    # 1. Root Logger 设置
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    _reset_handlers(root_logger)

    # 2. File Handler (Rotating)
    path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = ProcessSafeRotatingFileHandler(
        path,
        maxBytes=config.max_bytes,
        backupCount=config.backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    # 3. Console Handler
    if _should_attach_console(sys.stdout):
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        root_logger.addHandler(console_handler)


def _reset_handlers(root_logger: logging.Logger) -> None:
    """Remove stale handlers before reconfiguring logging."""
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()


def _should_attach_console(stream: TextIO) -> bool:
    """Attach console logs only for interactive TTY sessions."""
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())
