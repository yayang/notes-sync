import logging
import os
import stat
import tempfile
from datetime import date
from pathlib import Path

from notes_sync.core.locking import filesystem_lock_path, target_lock
from notes_sync.core.protocols import DiarySink
from notes_sync.core.write_policy import is_archived, monotonic_steps
from notes_sync.infrastructure.sink.formatting import with_steps_summary
from notes_sync.infrastructure.sink.obsidian.document import (
    ObsidianMarkup,
    find_generated_sections,
    parse_document,
    render_document,
)
from notes_sync.infrastructure.sink.obsidian.mapping import DiaryKey
from notes_sync.infrastructure.sink.obsidian.path_resolver import ObsidianPathResolver
from notes_sync.models.models import DiarySyncContext
from notes_sync.models.schema import SyncAction, SyncDecision

logger = logging.getLogger(__name__)


class ObsidianSink(DiarySink[str]):
    """Apply all diary mutations against the latest protected file state."""

    def __init__(self, vault_path: str | Path, *, dry_run: bool = False):
        self.vault_path = vault_path
        self.path_resolver = ObsidianPathResolver(vault_path)
        self.dry_run = dry_run

    def sink_data(
        self,
        diary_date: date,
        data: str,
        _: DiarySyncContext,
        sync_decision: SyncDecision,
    ) -> None:
        if sync_decision.action == SyncAction.SKIP:
            return
        file_path = self.path_resolver.get_diary_path(diary_date)
        if file_path.is_symlink():
            raise ValueError("Refusing to replace a diary symlink")
        metadata, body = parse_document(data)
        self._validate_date(metadata, diary_date)
        with target_lock(filesystem_lock_path(file_path)):
            if sync_decision.action == SyncAction.CREATE:
                find_generated_sections(body)
                self._create_file(file_path, data)
            elif sync_decision.action == SyncAction.UPDATE:
                self._update_file(file_path, data, diary_date)

    def patch_missing_steps(self, diary_date: date, steps: int) -> bool:
        """Fill a missing top-level value through the same protected commit boundary."""
        if isinstance(steps, bool) or not isinstance(steps, int) or steps < 0:
            raise ValueError("Steps must be a non-negative integer")
        file_path = self.path_resolver.get_diary_path(diary_date)
        if file_path.is_symlink():
            raise ValueError("Refusing to replace a diary symlink")
        with target_lock(filesystem_lock_path(file_path)):
            if not file_path.exists():
                return False
            original = file_path.read_bytes()
            metadata, body = parse_document(original.decode("utf-8"))
            self._validate_date(metadata, diary_date)
            if is_archived(metadata.get(DiaryKey.STATUS)) or DiaryKey.STEPS in metadata:
                return False
            metadata[DiaryKey.STEPS.value] = monotonic_steps(None, steps)
            sections = find_generated_sections(body)
            if sections is not None:
                body = self._steps_summary(body, sections.statistics, steps, only_existing_numeric=True)
            updated = render_document(metadata, body)
            parse_document(updated)
            if self.dry_run:
                logger.info("[ObsidianSink] Would patch steps for %s", diary_date)
            else:
                self._commit_file(file_path, updated, expected=original)
                logger.info("[ObsidianSink] Patched steps for %s", diary_date)
            return True

    def _create_file(self, file_path: Path, content: str) -> None:
        if file_path.exists():
            logger.info("[ObsidianSink] Diary already exists: %s", file_path.name)
            return
        if self.dry_run:
            logger.info("[ObsidianSink] Would create %s", file_path.name)
            return
        file_path.parent.mkdir(parents=True, exist_ok=True)
        if self._commit_file(file_path, content, expected=None):
            logger.info("[ObsidianSink] Created %s", file_path.name)

    def _update_file(
        self, file_path: Path, new_content: str, diary_date: date | None = None
    ) -> None:
        original = file_path.read_bytes()
        existing_metadata, existing_body = parse_document(original.decode("utf-8"))
        if diary_date is not None:
            self._validate_date(existing_metadata, diary_date)
        if is_archived(existing_metadata.get(DiaryKey.STATUS)):
            logger.info("[ObsidianSink] Skip archived %s", file_path.name)
            return

        new_metadata, new_body = parse_document(new_content)
        incoming = find_generated_sections(new_body)
        if incoming is None or incoming.statistics is None:
            raise ValueError("Generated diary is missing its Statistics heading")
        source_rows = new_content.legacy_rows if isinstance(new_content, ObsidianMarkup) else ()
        incoming_rows = (
            frozenset(new_body[incoming.time_entries].splitlines())
            if incoming.marked and incoming.time_entries is not None else frozenset()
        )
        existing = find_generated_sections(
            existing_body, preserve_unknown_statistics=incoming.marked,
            source_rows=source_rows, incoming_rows=incoming_rows,
        )
        if existing and existing.has_time_entries(existing_body) and not incoming.has_time_entries(new_body):
            logger.warning("[ObsidianSink] Skip empty time-entry update: %s", file_path.name)
            return
        if incoming.marked and existing and existing.opaque_timeline:
            raise ValueError("Cannot identify generated time entries in legacy diary")
        before = existing_body[:existing.start] if existing else existing_body
        after = existing_body[existing.end:] if existing else ""
        if existing and existing.preserved:
            after = "\n" + "\n".join(existing.preserved) + "\n" + after
        if not (before.strip() or after.strip()):
            logger.warning("[ObsidianSink] Skip %s: existing manual body is empty", file_path.name)
            return

        metadata = {**existing_metadata, **new_metadata}
        # Status belongs to the target, never reset it from a stale source snapshot.
        if DiaryKey.STATUS in existing_metadata:
            metadata[DiaryKey.STATUS.value] = existing_metadata[DiaryKey.STATUS]
        steps = monotonic_steps(
            existing_metadata.get(DiaryKey.STEPS), new_metadata.get(DiaryKey.STEPS)
        )
        if steps is not None:
            metadata[DiaryKey.STEPS.value] = steps
        if before and not before.endswith("\n"):
            before += "\n\n"
        incoming_body = self._steps_summary(new_body[:incoming.end], incoming.statistics, steps)
        generated = incoming_body[incoming.start:]
        if after and not generated.endswith("\n"):
            generated += "\n"
        updated = render_document(metadata, before + generated + after)
        parse_document(updated)
        if self.dry_run:
            logger.info("[ObsidianSink] Would update %s", file_path.name)
            return
        self._commit_file(file_path, updated, expected=original)
        logger.info("[ObsidianSink] Updated %s", file_path.name)

    @staticmethod
    def _steps_summary(
        body: str, statistics: slice | None, steps: int | None, *, only_existing_numeric: bool = False,
    ) -> str:
        if statistics is None:
            return body
        summary = with_steps_summary(body[statistics], steps, only_existing_numeric=only_existing_numeric)
        if summary and not summary.endswith("\n") and statistics.stop < len(body):
            summary += "\n"
        return body[:statistics.start] + summary + body[statistics.stop:]

    @staticmethod
    def _validate_date(metadata: dict, diary_date: date) -> None:
        stored_date = metadata.get(DiaryKey.DATE)
        if stored_date is not None and str(stored_date) != diary_date.isoformat():
            raise ValueError("Diary frontmatter date does not match its target date")

    @staticmethod
    def _commit_file(file_path: Path, content: str, *, expected: bytes | None) -> bool:
        """Publish a complete file; fail if a non-cooperating editor changed the snapshot.

        The lock coordinates this application's writers. External editors do not share
        it, so the final snapshot check narrows but cannot eliminate their TOCTOU race.
        """
        temporary: Path | None = None
        try:
            if file_path.is_symlink():
                raise ValueError("Refusing to replace a diary symlink")
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=file_path.parent,
                prefix=f".{file_path.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if expected is None:
                try:
                    os.link(temporary, file_path)
                except FileExistsError:
                    logger.info("[ObsidianSink] Concurrently created %s; preserving it", file_path.name)
                    return False
            else:
                mode = stat.S_IMODE(file_path.stat().st_mode)
                if file_path.read_bytes() != expected:
                    raise RuntimeError(f"Diary changed before commit: {file_path.name}")
                temporary.chmod(mode)
                os.replace(temporary, file_path)
            return True
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
