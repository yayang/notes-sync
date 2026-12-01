"""Bounded, per-target coordination between this application's local writers."""

import fcntl
import hashlib
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def lock_directory() -> Path:
    state_root = (
        Path.home() / "Library" / "Application Support"
        if sys.platform == "darwin"
        else Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    )
    return Path(os.environ.get("NOTES_SYNC_LOCK_DIR", state_root / "notes-sync" / "locks"))


@contextmanager
def target_lock(key: str, timeout: float = 30.0) -> Iterator[None]:
    directory = lock_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    filename = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
    descriptor = os.open(
        directory / filename, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for diary write lock")
                time.sleep(0.05)
        yield
    finally:
        # Keep the inode: removing a lock file would let concurrent writers lock
        # different inodes for the same business target.
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
