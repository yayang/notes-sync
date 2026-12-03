#!/usr/bin/env python3
"""Prepare both LaunchAgents, then reload with recoverable definitions and state."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
for import_root in (PROJECT_ROOT, PROJECT_ROOT / "src"):
    if str(import_root) not in sys.path:
        sys.path.insert(0, str(import_root))

from notes_sync.core.locking import target_lock
from scripts.render_launchd import render_launchd


SCHEDULE_COMMANDS = {
    "com.notes-sync.hourly": "run",
    "com.notes-sync.create-diary": "create-diary",
}
LABELS = tuple(SCHEDULE_COMMANDS)


@dataclass(frozen=True)
class ScheduleSnapshot:
    label: str
    destination: Path
    content: bytes | None
    mode: int
    loaded: bool


def _launchctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["launchctl", *arguments],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def _is_loaded(domain: str, label: str) -> bool:
    result = _launchctl("print", f"{domain}/{label}")
    if result.returncode == 0:
        return True
    message = result.stderr.casefold()
    if "could not find service" in message or "service not found" in message:
        return False
    raise RuntimeError(f"Cannot determine loaded state for {label}: {result.stderr.strip()}")


def _bootout(domain: str, label: str) -> None:
    result = _launchctl("bootout", f"{domain}/{label}")
    # An error can still leave the job unloaded. Verify the authoritative state.
    if _is_loaded(domain, label):
        raise RuntimeError(f"Cannot unload {label}: {result.stderr.strip()}")


def _bootstrap(domain: str, label: str, definition: Path) -> None:
    result = _launchctl("bootstrap", domain, str(definition))
    if result.returncode != 0:
        raise RuntimeError(f"Cannot load {label}: {result.stderr.strip()}")
    if not _is_loaded(domain, label):
        raise RuntimeError(f"Load returned success but {label} is not registered")


def _atomic_write(destination: Path, content: bytes, mode: int) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(mode)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_job(label: str, config: dict) -> None:
    arguments = config.get("ProgramArguments")
    if (
        not isinstance(arguments, list)
        or len(arguments) < 4
        or not all(isinstance(argument, str) and argument for argument in arguments)
        or arguments[1:4] != ["-m", "notes_sync.cli", SCHEDULE_COMMANDS[label]]
        or config.get("Program", arguments[0]) != arguments[0]
    ):
        raise ValueError(f"Invalid ProgramArguments for {label}")

    executable = Path(arguments[0])
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f"LaunchAgent executable is unavailable for {label}: {executable}")

    working_directory = config.get("WorkingDirectory")
    if not isinstance(working_directory, str):
        raise ValueError(f"Missing WorkingDirectory for {label}")
    cwd = Path(working_directory)
    if not cwd.is_absolute() or not cwd.is_dir():
        raise ValueError(f"LaunchAgent working directory is unavailable for {label}: {cwd}")

    overrides = config.get("EnvironmentVariables", {})
    if not isinstance(overrides, dict) or not all(isinstance(value, str) for value in overrides.values()):
        raise ValueError(f"Invalid EnvironmentVariables for {label}")
    # Interactive application settings must not mask missing settings in the job.
    environment = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR") if key in os.environ}
    environment.update(overrides)

    validator = [*arguments[:3], "validate-config", *arguments[4:]]
    try:
        result = subprocess.run(
            validator, cwd=cwd, env=environment, capture_output=True, text=True,
            check=False, timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Configuration validator timed out for {label}") from error
    except OSError as error:
        raise RuntimeError(f"Cannot start configuration validator for {label}: {error.strerror}") from error
    if result.returncode != 0:
        raise ValueError(
            f"Configuration preflight failed for {label} (exit {result.returncode}). "
            f"Run notes_sync.cli validate-config from {cwd} with the rendered options."
        )
    if result.stdout.strip() != "Configuration is valid.":
        raise RuntimeError(f"Configuration validator did not confirm success for {label}")


def _prepare(project_root: Path, log_dir: Path, staged_dir: Path) -> dict[str, bytes]:
    prepared = {}
    for label in LABELS:
        staged = staged_dir / f"{label}.plist"
        render_launchd(
            project_root / "deploy" / "macos" / staged.name,
            staged,
            project_root,
            log_dir,
        )
        content = staged.read_bytes()
        config = plistlib.loads(content)
        if not isinstance(config, dict) or config.get("Label") != label:
            raise ValueError(f"Invalid LaunchAgent label in {staged.name}")
        _validate_job(label, config)
        prepared[label] = content
    return prepared


def _snapshot(agents_dir: Path, domain: str) -> list[ScheduleSnapshot]:
    snapshots = []
    for label in LABELS:
        destination = agents_dir / f"{label}.plist"
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            raise ValueError(f"LaunchAgent destination is not a regular file: {destination}")
        content = destination.read_bytes() if destination.exists() else None
        mode = destination.stat().st_mode & 0o777 if content is not None else 0o644
        loaded = _is_loaded(domain, label)
        if loaded and content is None:
            raise RuntimeError(f"Cannot back up loaded {label}: its definition is missing")
        if loaded and content is not None:
            # A loaded job with an invalid on-disk definition cannot be restored
            # reliably. Reject it before stopping either job.
            try:
                original = plistlib.loads(content)
            except plistlib.InvalidFileException as error:
                raise ValueError(f"Cannot restore loaded {label}: invalid original plist") from error
            if not isinstance(original, dict) or original.get("Label") != label:
                raise ValueError(f"Cannot restore loaded {label}: original label mismatch")
        snapshots.append(ScheduleSnapshot(label, destination, content, mode, loaded))
    return snapshots


def _backup(snapshots: list[ScheduleSnapshot], agents_dir: Path) -> Path:
    backup_dir = Path(tempfile.mkdtemp(prefix=".notes-sync-backup-", dir=agents_dir))
    state = []
    for item in snapshots:
        if item.content is not None:
            path = backup_dir / item.destination.name
            path.write_bytes(item.content)
            path.chmod(item.mode)
        state.append({"label": item.label, "existed": item.content is not None, "loaded": item.loaded})
    (backup_dir / "state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    return backup_dir


def _restore(changed: list[ScheduleSnapshot], domain: str) -> list[str]:
    failures = []
    for item in reversed(changed):
        # Restore definitions even when querying or stopping a job fails.
        try:
            if item.content is None:
                item.destination.unlink(missing_ok=True)
            else:
                _atomic_write(item.destination, item.content, item.mode)
        except Exception as error:
            failures.append(f"{item.label} definition: {error}")
            continue
        try:
            if _is_loaded(domain, item.label):
                _bootout(domain, item.label)
            if item.loaded:
                _bootstrap(domain, item.label, item.destination)
        except Exception as error:
            failures.append(f"{item.label} registration: {error}")
    return failures


def restart_schedules(project_root: Path, log_dir: Path, agents_dir: Path) -> None:
    """Recover definitions and registration; RunAtLoad task effects are separate."""
    project_root = project_root.resolve()
    agents_dir = agents_dir.expanduser().resolve()
    domain = f"gui/{os.getuid()}"
    with target_lock(f"launchd:{domain}:{','.join(LABELS)}"):
        with tempfile.TemporaryDirectory(prefix="notes-sync-render-") as staging:
            prepared = _prepare(project_root, log_dir, Path(staging))
        agents_dir.mkdir(parents=True, exist_ok=True)
        snapshots = _snapshot(agents_dir, domain)
        backup_dir = _backup(snapshots, agents_dir)
        changed: list[ScheduleSnapshot] = []
        try:
            for item in snapshots:
                changed.append(item)
                _atomic_write(item.destination, prepared[item.label], item.mode)
                if item.loaded:
                    _bootout(domain, item.label)
                _bootstrap(domain, item.label, item.destination)
        except BaseException as error:
            failures = _restore(changed, domain)
            detail = (
                "; manual recovery required for " + "; ".join(failures)
                if failures
                else "; saved on-disk definitions and loaded/unloaded state restored; previous live parameters were not verified"
            )
            raise RuntimeError(
                f"Schedule reload failed: {error}{detail}. Backups: {backup_dir}"
            ) from error
        try:
            shutil.rmtree(backup_dir)
        except OSError as error:
            print(f"Schedules reloaded; backup retained at {backup_dir}: {error}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--agents-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        restart_schedules(args.project_root, args.log_dir, args.agents_dir)
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1
    print(
        "Both schedules are registered. Check hourly.log and create-diary.log "
        f"in {args.log_dir.expanduser().resolve()} for RunAtLoad results."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
