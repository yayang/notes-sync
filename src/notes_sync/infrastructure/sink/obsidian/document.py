"""Parse the frontmatter and generated sections shared by Obsidian readers/writers."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby, takewhile
from typing import Any, NamedTuple

import yaml
from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.token import Token

from notes_sync.infrastructure.processors.summary.mapping import LabelKey, STATISTICS_LABELS
from notes_sync.infrastructure.sink.obsidian.mapping import DiaryKey, SectionKey
from notes_sync.models.models import SleepStatus


GENERATED_START = "<!-- notes-sync:generated:start -->"
GENERATED_END = "<!-- notes-sync:generated:end -->"
_BOUNDARY_PROBE = "<!-- notes-sync:boundary-probe -->"
_OBSIDIAN_INLINE_TOKEN = re.compile(r"\\[\\`%]|`+|%%")
_TIME_ENTRY_LINE = re.compile(
    r"(?P<marker> {0,3}-)(?P<gap>[ \t]+)"
    r"\d{1,2}:\d{2}[ \t]*[-–—][ \t]*\d{1,2}:\d{2}[ \t]*:"
)
_LIST_BLOCKS = ("bullet_list_open", "ordered_list_open")
_LINE_END = re.compile(r"\r\n?|\n")
_STATISTIC_LABELS = "|".join(map(re.escape, STATISTICS_LABELS.values()))
_SLEEP_LABELS = "|".join(map(re.escape, (LabelKey.BED_TIME_PREV, LabelKey.UP_TIME)))
_SLEEP_STATUSES = "|".join(map(re.escape, (*SleepStatus, "N/A")))
_HOURS = r"\d+(?:\.\d+)?h"
# A comma without a following space is part of the topic name.
_BREAKDOWN_ITEM = rf"[^\s,()](?:[^,()\r\n]|,(?! ))*\({_HOURS}\)"
_LEGACY_STATISTICS_LINES = (
    re.compile(rf"(?:{_STATISTIC_LABELS})\({_HOURS}\)(?:: {_BREAKDOWN_ITEM}(?:, {_BREAKDOWN_ITEM})*)?"),
    re.compile(rf"(?:{_SLEEP_LABELS})\((?:\d{{1,2}}:\d{{2}}|N/A)\): (?:{_SLEEP_STATUSES})"),
    re.compile(rf"{re.escape(LabelKey.LINGER_MINUTES)}: \d+ min"),
    re.compile(rf"{re.escape(LabelKey.STEPS)}: \d+(?:,\d{{3}})* steps"),
)


class _Boundary(NamedTuple):
    label: str
    start: int
    end: int
    legacy_lists: tuple[list[slice], ...] = ()
    legacy_paragraph: slice | None = None
    legacy_divider: int | None = None
    legacy_tail_lists: tuple[list[slice], ...] = ()


class ObsidianMarkup(str):
    """Rendered diary carrying source evidence for the one-time legacy migration."""

    legacy_rows: tuple[str, ...]

    def __new__(cls, text: str, legacy_rows: tuple[str, ...]) -> 'ObsidianMarkup':
        markup = super().__new__(cls, text)
        markup.legacy_rows = legacy_rows
        return markup


@dataclass(frozen=True)
class GeneratedSections:
    start: int
    end: int
    statistics: slice | None
    time_entries: slice | None
    marked: bool = False
    opaque_timeline: bool = False
    preserved: tuple[str, ...] = ()

    def has_time_entries(self, body: str) -> bool:
        return self.time_entries is not None and bool(body[self.time_entries].strip())


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        seen = set()
        for key_node, _value in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError("Duplicate diary YAML key")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def parse_document(content: str) -> tuple[dict[str, Any], str]:
    """Read only standalone frontmatter boundaries, failing closed on malformed state."""
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n \t") != "---":
        raise ValueError("Diary has no YAML frontmatter")
    for index, line in enumerate(lines[1:], 1):
        if line.rstrip("\r\n \t") == "---":
            try:
                metadata = yaml.load("".join(lines[1:index]), Loader=_UniqueKeyLoader)
            except (yaml.YAMLError, TypeError) as error:
                raise ValueError("Invalid diary YAML frontmatter") from error
            if metadata is None:
                metadata = {}
            if not isinstance(metadata, dict):
                raise ValueError("Diary frontmatter must be a mapping")
            status = metadata.get(DiaryKey.STATUS)
            if status is not None and not isinstance(status, str):
                raise ValueError("Diary status must be text")
            steps = metadata.get(DiaryKey.STEPS)
            if steps is not None and (
                isinstance(steps, bool) or not isinstance(steps, int) or steps < 0
            ):
                raise ValueError("Diary steps must be a non-negative integer")
            return metadata, "".join(lines[index + 1 :])
    raise ValueError("Diary YAML frontmatter is not closed")


def render_document(metadata: dict[str, Any], body: str) -> str:
    yaml_text = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
    return f"---\n{yaml_text}---\n{body}"


def has_time_entries(body: str) -> bool:
    sections = find_generated_sections(body)
    return sections is not None and sections.has_time_entries(body)


def find_generated_sections(
    body: str, *, preserve_unknown_statistics: bool = False,
    source_rows: tuple[str, ...] = (), incoming_rows: frozenset[str] = frozenset(),
) -> GeneratedSections | None:
    """Locate the marked block or the unambiguous range of legacy headings."""
    boundaries, open_markup = _body_boundaries(body)
    markers = [item for item in boundaries if item.label in (GENERATED_START, GENERATED_END)]
    if markers:
        if [item.label for item in markers] != [GENERATED_START, GENERATED_END]:
            raise ValueError("Diary must have one complete generated section marker pair")
        opening, closing = markers
        headings = [item for item in boundaries if opening.end <= item.start < closing.start]
        stats, entries = _find_managed_headings(headings)
        if stats is None or entries is None:
            raise ValueError("Marked generated section is missing its headings")
        return GeneratedSections(
            opening.start, closing.end, slice(stats.end, entries.start), slice(entries.end, closing.start),
            marked=True,
        )

    first_timeline = next((item for item in boundaries if item.label == SectionKey.TIME_ENTRIES), None)
    divider = first_timeline.legacy_divider if first_timeline is not None else None
    if open_markup and divider is None:
        raise ValueError("Cannot locate generated sections in an unclosed Markdown block")
    legacy_headings = boundaries
    if divider is not None:
        # A visible divider also proves insertion is safe before any unclosed manual block.
        legacy_headings = [item for item in boundaries if item.start < divider]
        if not any(item.label == SectionKey.STATISTICS for item in legacy_headings):
            later_statistics = next((
                item for item in boundaries if item.start > divider and item.label == SectionKey.STATISTICS
            ), None)
            if later_statistics is not None and any(
                item.start > later_statistics.start and item.label == SectionKey.TIME_ENTRIES
                for item in boundaries
            ):
                raise ValueError("Ambiguous legacy time entries across the Obsidian divider")
    stats, entries = _find_managed_headings(legacy_headings)
    if stats is None and entries is None:
        return None
    first = stats if stats is not None else entries
    last = entries if entries is not None else stats
    assert first is not None and last is not None
    if any(first.start < item.start < last.start for item in boundaries):
        raise ValueError("Legacy diary has a manual heading between its generated headings")
    end = next((item.start for item in boundaries if item.start > last.start), len(body))
    preserved: tuple[str, ...] = ()
    if entries is not None:
        adopted = _verified_divider_rows(body, entries, source_rows, incoming_rows)
        end, preserved = _legacy_time_entries(body, entries, end, adopted)
    statistics = None
    if stats is not None:
        stats_end = entries.start if entries else end
        statistics, notes = _legacy_statistics(body, stats, preserve_unknown_statistics)
        extra = body[statistics.stop:stats_end]
        if extra.strip():
            notes = (*notes, extra)
        preserved = (*notes, *preserved)
    time_entries = slice(entries.end, end) if entries else None
    opaque_timeline = (
        entries is not None and not entries.legacy_lists
        and time_entries is not None and bool(body[time_entries].strip())
    )
    return GeneratedSections(
        first.start, end, statistics, time_entries, opaque_timeline=opaque_timeline,
        preserved=preserved,
    )


def _legacy_statistics(
    body: str, heading: _Boundary, preserve_unknown: bool,
) -> tuple[slice, tuple[str, ...]]:
    """Recover the old summary paragraph without claiming adjacent Markdown blocks."""
    paragraph = heading.legacy_paragraph
    if paragraph is None or paragraph.start != heading.end:
        return slice(heading.end, heading.end), ()
    if not preserve_unknown:
        return paragraph, ()
    lines = body[paragraph].splitlines(keepends=True)
    notes = tuple("".join(group) for generated, group in groupby(lines, _is_legacy_statistic) if not generated)
    return paragraph, notes


def _is_legacy_statistic(line: str) -> bool:
    text = line.rstrip("\r\n")
    return any(pattern.fullmatch(text) for pattern in _LEGACY_STATISTICS_LINES)


def _verified_divider_rows(
    body: str, heading: _Boundary, source_rows: tuple[str, ...], incoming_rows: frozenset[str],
) -> slice | None:
    divider = heading.legacy_divider
    if divider is None or not (source_rows or incoming_rows):
        return None
    anchors = [
        (body[item.start:_line_end(body, item.start, item.stop)], item.start)
        for items in heading.legacy_lists for item in items
        if _TIME_ENTRY_LINE.match(body, item.start, item.stop)
    ]
    if not anchors:
        return None
    tail_items = {
        item.start: item for items in heading.legacy_tail_lists for item in items
        if _TIME_ENTRY_LINE.match(body, item.start, item.stop)
    }
    if not tail_items:
        return None

    matches = []
    for index, row in enumerate(source_rows):
        first_line, *continuation = _LINE_END.split(row, maxsplit=1)
        if continuation:
            for anchor, start in anchors:
                if anchor == first_line:
                    stop = _match_source_row(body, start, row)
                    if stop is not None and start < divider < stop:
                        matches.append((index, start, stop))
    if len(matches) > 1:
        raise ValueError("Ambiguous legacy time entries across the Obsidian divider")

    adopted = None
    if matches:
        index, start, stop = matches[0]
        first_row_end = stop
        tail_list_items = [item for items in heading.legacy_tail_lists for item in items]
        for following in source_rows[index + 1:]:
            item = tail_items.get(stop)
            if item is None:
                break
            matched = _match_source_row(body, stop, following)
            if (
                matched is None
                or _splits_list_item(body, matched, tail_list_items)
                or _body_boundaries(following)[1]
            ):
                break
            stop = matched
        if stop > first_row_end:
            adopted = slice(start, stop)

    source_first_lines = {_LINE_END.split(row, maxsplit=1)[0] for row in source_rows}
    known_rows = incoming_rows | source_first_lines
    adopted_end = adopted.stop if adopted is not None else divider
    for start, item in tail_items.items():
        if start >= adopted_end and body[start:_line_end(body, start, item.stop)] in known_rows:
            raise ValueError("Ambiguous legacy time entries across the Obsidian divider")
    return adopted


def _splits_list_item(body: str, position: int, items: list[slice]) -> bool:
    return any(
        item.start < position < item.stop and body[position:item.stop].strip()
        for item in items
    )


def _line_end(body: str, start: int, stop: int) -> int:
    match = _LINE_END.search(body, start, stop)
    return match.start() if match is not None else stop


def _match_source_row(body: str, start: int, row: str) -> int | None:
    """Match an original source row, allowing only a change of line endings."""
    lines = _LINE_END.split(row)
    for index, line in enumerate(lines):
        if not body.startswith(line, start):
            return None
        stop = start + len(line)
        ending = _LINE_END.match(body, stop)
        if ending is None and (stop != len(body) or index < len(lines) - 1):
            return None
        start = ending.end() if ending is not None else stop
    return start


def _legacy_time_entries(
    body: str, heading: _Boundary, section_end: int, adopted: slice | None,
) -> tuple[int, tuple[str, ...]]:
    """Replace each old time row while keeping continuations and trailing prose."""
    if heading.legacy_divider is not None:
        section_end = min(section_end, heading.legacy_divider)
    if not heading.legacy_lists:
        # Empty generated timelines can have a separate manual paragraph below them.
        first_line = body[heading.end:section_end].splitlines()[:1]
        return (section_end if first_line and first_line[0].strip() else heading.end), ()
    preserved = []
    end = heading.end
    for index, items in enumerate(heading.legacy_lists):
        if not items or not _TIME_ENTRY_LINE.match(body, items[0].start, items[0].stop):
            if index:
                # Keep this block as interstitial text or as part of the manual tail.
                continue
            raise ValueError("Legacy diary has mixed content in its generated time entries")
        between = body[end:items[0].start]
        if between.strip():
            if not index:
                raise ValueError("Legacy diary has mixed content in its generated time entries")
            preserved.append(between)
        for item in items:
            if adopted is not None and item.start == adopted.start:
                return adopted.stop, tuple(preserved)
            lines = body[item].splitlines(keepends=True)
            content_end = len(lines)
            while content_end and not lines[content_end - 1].strip():
                content_end -= 1
            if not content_end:
                raise ValueError("Legacy diary has an empty item in its generated time entries")
            # Only the first line of a root time item belongs to the generated row.
            time_entry = _TIME_ENTRY_LINE.match(lines[0])
            if time_entry:
                notes, owns_trailing_lines = _detach_list_continuation(
                    lines[1:], content_end - 1, time_entry,
                )
                if owns_trailing_lines:
                    content_end = len(lines)
            else:
                notes = "".join(lines[:content_end])
            if notes:
                preserved.append(notes)
            end = item.start + sum(map(len, lines[:content_end]))
    return end, tuple(preserved)


def _detach_list_continuation(
    lines: list[str], content_end: int, time_entry: re.Match[str],
) -> tuple[str, bool]:
    """Keep the continuation's Markdown blocks at their original relative indent."""
    if not content_end:
        return "", False
    marker, gap = time_entry.group("marker", "gap")
    content_indent = len((marker + gap).expandtabs(4))
    if content_indent - len(marker) > 4:
        content_indent = len(marker) + 1  # CommonMark's extra spaces are part of the content.

    prefixes = [len(line) - len(line.lstrip(" \t")) for line in lines]
    columns = [len(line[:length].expandtabs(4)) for line, length in zip(lines, prefixes)]
    if any(line.strip() and width >= 4 for line, width in zip(lines, columns)):
        lines = [
            " " * (width - content_indent) + line[length:] if width >= content_indent else line
            for line, length, width in zip(lines, prefixes, columns)
        ]
    return _protect_detached_markup(lines, content_end)


def _protect_detached_markup(lines: list[str], content_end: int) -> tuple[str, bool]:
    text = "".join(lines[:content_end])
    boundaries, open_markup = _body_boundaries(text)
    if open_markup:
        # The old list implicitly contained the literal block. Keep a container after detaching it.
        return "".join("> " + line for line in lines), True
    for boundary in reversed(boundaries):
        if boundary.label in (GENERATED_START, GENERATED_END):
            # Preserve the comment while preventing it from becoming a root control.
            text = text[:boundary.start] + "> " + text[boundary.start:]
    return text, False


def _find_managed_headings(
    headings: list[_Boundary],
) -> tuple[_Boundary | None, _Boundary | None]:
    statistics = [item for item in headings if item.label == SectionKey.STATISTICS]
    time_entries = [item for item in headings if item.label == SectionKey.TIME_ENTRIES]
    if len(statistics) > 1 or len(time_entries) > 1:
        raise ValueError("Diary has duplicate generated section headings")
    stats = statistics[0] if statistics else None
    entries = time_entries[0] if time_entries else None
    if stats and entries and stats.start > entries.start:
        raise ValueError("Diary generated section headings are out of order")
    return stats, entries


def _body_boundaries(body: str) -> tuple[list[_Boundary], bool]:
    """Read root Markdown blocks with offsets into the original file."""
    # A probe hidden inside a literal block means appending new headings is unsafe.
    probe_start = len(body) + 2
    source = f"{body}\n\n{_BOUNDARY_PROBE}\n"
    line_offsets = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", source))]
    tokens = _MARKDOWN.parse(source)
    boundaries: list[_Boundary] = []
    open_markup = True
    for index, token in enumerate(tokens):
        if token.level != 0 or token.map is None:
            continue
        start, end = (line_offsets[line] for line in token.map)
        if token.type == "heading_open":
            heading = f"{token.markup} {tokens[index + 1].content}"
            legacy_lists: tuple[list[slice], ...] = ()
            legacy_divider = None
            legacy_tail_lists: tuple[list[slice], ...] = ()
            if heading == SectionKey.TIME_ENTRIES:
                legacy_lists, legacy_divider, legacy_tail_lists = _legacy_timeline(
                    tokens, index, line_offsets, len(body),
                )
            paragraph = None
            if heading == SectionKey.STATISTICS:
                following = next(_following_root_blocks(tokens, index), None)
                if following is not None and following[1].type == "paragraph_open":
                    paragraph = _token_span(following[1], line_offsets, len(body))
            boundaries.append(_Boundary(
                heading, start, min(end, len(body)), legacy_lists, paragraph, legacy_divider, legacy_tail_lists,
            ))
        elif token.type == "html_block":
            marker = token.content.strip()
            if marker in (GENERATED_START, GENERATED_END):
                boundaries.append(_Boundary(marker, start, min(end, len(body))))
            if start == probe_start and marker == _BOUNDARY_PROBE:
                open_markup = False
    return boundaries, open_markup


def _following_root_blocks(tokens: list[Token], index: int) -> Iterator[tuple[int, Token]]:
    for position in range(index + 1, len(tokens)):
        token = tokens[position]
        if token.level == 0 and token.map is not None:
            yield position, token


def _token_span(token: Token, offsets: list[int], body_end: int) -> slice:
    assert token.map is not None
    start, end = (offsets[line] for line in token.map)
    return slice(start, min(end, body_end))


def _legacy_timeline(
    tokens: list[Token], heading_index: int, offsets: list[int], body_end: int,
) -> tuple[tuple[list[slice], ...], int | None, tuple[list[slice], ...]]:
    lists: list[list[slice]] = []
    tail_lists: list[list[slice]] = []
    divider = None
    for index, token in _following_root_blocks(tokens, heading_index):
        if token.type == "hr":
            if divider is None:
                divider = _token_span(token, offsets, body_end).start
        if token.type == "heading_open" and divider is None:
            break
        if token.type == "html_block" and token.content.strip() in (GENERATED_END, _BOUNDARY_PROBE):
            break
        if token.type in _LIST_BLOCKS:
            children = takewhile(lambda child: child.level > 0, tokens[index + 1:])
            destination = lists if divider is None else tail_lists
            destination.append([
                _token_span(child, offsets, body_end)
                for child in children if child.level == 1 and child.type == "list_item_open"
            ])
    return tuple(lists), divider, tuple(tail_lists)


def _has_open_obsidian_comment(text: str) -> bool:
    """Check whether a line has an unmatched %% outside inline code."""
    inside = False
    cursor = 0
    while cursor < len(text):
        if inside:
            closing = text.find("%%", cursor)
            if closing < 0:
                return True
            cursor = closing + 2
            inside = False
            continue
        token = _OBSIDIAN_INLINE_TOKEN.search(text, cursor)
        if token is None:
            break
        cursor = token.end()
        if token[0] == "%%":
            inside = True
        elif token[0].startswith("`"):
            closing_span = re.compile(rf"(?<!`)`{{{len(token[0])}}}(?!`)").search(text, cursor)
            if closing_span:
                cursor = closing_span.end()
    return inside


def _obsidian_comment(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if state.is_code_block(start):
        return False
    text = state.src[state.bMarks[start] + state.tShift[start]:state.eMarks[start]]
    if not _has_open_obsidian_comment(text):
        return False
    if silent:
        return True
    current = start + 1
    while current < end:
        if state.sCount[current] < state.blkIndent and not state.isEmpty(current):
            break
        text = state.src[state.bMarks[current]:state.eMarks[current]]
        current += 1
        if "%%" in text:
            break
    state.line = current
    token = state.push("obsidian_comment", "", 0)
    token.map = [start, current]
    return True


_MARKDOWN = MarkdownIt("commonmark")
_MARKDOWN.block.ruler.before("heading", "obsidian_comment", _obsidian_comment, {"alt": ["paragraph"]})
