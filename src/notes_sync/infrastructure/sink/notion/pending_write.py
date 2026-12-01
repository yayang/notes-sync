"""Durable fence for writes whose remote result must be reconciled manually."""

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from notes_sync.core.locking import lock_directory


def pending_path(key: str) -> Path:
    name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"
    return lock_directory() / "pending" / name


def assert_no_pending(key: str) -> None:
    path = pending_path(key)
    if path.exists() or path.is_symlink():
        raise RuntimeError(f"Notion write result requires reconciliation: {path}")


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prepare_pending(key: str, method: str, url: str, payload: bytes) -> Path:
    """Persist before dispatch; callers hold the target's lock throughout."""
    path = pending_path(key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "version": 1,
        "target": key,
        "method": method,
        "url": url,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
    }
    descriptor = os.open(
        path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(path.parent)
        _sync_directory(path.parent.parent)
    except Exception as error:
        # Even an incomplete marker is a fence. Never remove an unknown result
        # on startup merely because its record cannot be decoded.
        raise RuntimeError(f"Cannot persist Notion pending write: {path}") from error
    return path


def clear_pending(path: Path) -> None:
    path.unlink()
    _sync_directory(path.parent)
