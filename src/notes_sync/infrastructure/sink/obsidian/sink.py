import logging
import os
import stat
import tempfile
from datetime import date
from pathlib import Path

from notes_sync.core.locking import target_lock
from notes_sync.core.protocols import DiarySink
from notes_sync.core.write_policy import is_archived, monotonic_steps
from notes_sync.infrastructure.sink.formatting import with_steps_summary
from notes_sync.infrastructure.sink.obsidian.document import (
    heading_offset,
    has_time_entries,
    parse_document,
    render_document,
)
from notes_sync.infrastructure.sink.obsidian.mapping import DiaryKey, SectionKey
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
        metadata, _body = parse_document(data)
        self._validate_date(metadata, diary_date)
        with target_lock(str(file_path.resolve())):
            if sync_decision.action == SyncAction.CREATE:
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
        with target_lock(str(file_path.resolve())):
            if not file_path.exists():
                return False
            original = file_path.read_bytes()
            metadata, body = parse_document(original.decode("utf-8"))
            self._validate_date(metadata, diary_date)
            if is_archived(metadata.get(DiaryKey.STATUS)) or DiaryKey.STEPS in metadata:
                return False
            metadata[DiaryKey.STEPS.value] = monotonic_steps(None, steps)
            body = self._steps_summary(body, steps, only_existing_numeric=True)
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
        if has_time_entries(existing_body) and not has_time_entries(new_body):
            logger.warning("[ObsidianSink] Skip empty time-entry update: %s", file_path.name)
            return
        stats_offset = heading_offset(existing_body, SectionKey.STATISTICS)
        manual_body = (
            existing_body[:stats_offset] if stats_offset is not None else existing_body
        )
        if not manual_body.strip():
            logger.warning("[ObsidianSink] Skip %s: existing manual body is empty", file_path.name)
            return
        new_stats = heading_offset(new_body, SectionKey.STATISTICS)
        if new_stats is None:
            raise ValueError("Generated diary is missing its Statistics heading")

        metadata = {**existing_metadata, **new_metadata}
        # Status belongs to the target, never reset it from a stale source snapshot.
        if DiaryKey.STATUS in existing_metadata:
            metadata[DiaryKey.STATUS.value] = existing_metadata[DiaryKey.STATUS]
        steps = monotonic_steps(
            existing_metadata.get(DiaryKey.STEPS), new_metadata.get(DiaryKey.STEPS)
        )
        if steps is not None:
            metadata[DiaryKey.STEPS.value] = steps
        if manual_body and not manual_body.endswith("\n"):
            manual_body += "\n\n"
        generated = new_body[new_stats:]
        generated = self._steps_summary(generated, steps)
        updated = render_document(metadata, manual_body + generated)
        parse_document(updated)
        if self.dry_run:
            logger.info("[ObsidianSink] Would update %s", file_path.name)
            return
        self._commit_file(file_path, updated, expected=original)
        logger.info("[ObsidianSink] Updated %s", file_path.name)

    @staticmethod
    def _steps_summary(body: str, steps: int | None, *, only_existing_numeric: bool = False) -> str:
        stats = heading_offset(body, SectionKey.STATISTICS)
        if stats is None:
            return body
        entries = heading_offset(body[stats:], SectionKey.TIME_ENTRIES)
        end = stats + entries if entries is not None else len(body)
        return body[:stats] + with_steps_summary(body[stats:end], steps, only_existing_numeric=only_existing_numeric) + body[end:]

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
