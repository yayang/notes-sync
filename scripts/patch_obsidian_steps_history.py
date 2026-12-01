#!/usr/bin/env python3
"""Patch missing Obsidian frontmatter `steps` from a local steps file."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from notes_sync.config.settings import get_settings
from notes_sync.infrastructure.sink.obsidian.sink import ObsidianSink


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Patch missing Obsidian frontmatter steps from a steps file."
    )
    parser.add_argument(
        "steps_file",
        type=Path,
        help="Input steps file path.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write changes. Default is dry-run.",
    )
    return parser.parse_args()


def _load_steps(path: Path) -> dict[date, int]:
    if not path.exists():
        raise FileNotFoundError(f"Steps file not found: {path}")

    mapping: dict[date, int] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw_line.strip():
            continue
        parts = raw_line.split(",")
        if len(parts) != 2:
            raise ValueError(f"Invalid format at line {lineno}: {raw_line}")
        day = date.fromisoformat(parts[0])
        steps = int(parts[1])
        if steps < 0:
            raise ValueError(f"Negative steps at line {lineno}")
        if day in mapping:
            raise ValueError(f"Duplicate date at line {lineno}: {day.isoformat()}")
        mapping[day] = steps
    if not mapping:
        raise ValueError("Steps file is empty.")
    return mapping


def main() -> int:
    args = _parse_args()
    steps_mapping = _load_steps(args.steps_file)
    sink = ObsidianSink(get_settings().OBSIDIAN_VAULT_PATH, dry_run=not args.apply)

    patched_count = 0
    skipped_count = 0
    for day in sorted(steps_mapping):
        if sink.patch_missing_steps(day, steps_mapping[day]):
            print(f"patch {day.isoformat()}: steps={steps_mapping[day]}")
            patched_count += 1
        else:
            print(f"skip {day.isoformat()}: missing file, archived diary, or existing steps")
            skipped_count += 1

    mode = "apply" if args.apply else "dry-run"
    print(f"{mode} summary: patched={patched_count}, skipped={skipped_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
