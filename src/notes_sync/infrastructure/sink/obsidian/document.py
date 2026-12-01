"""Parse the frontmatter and generated sections shared by Obsidian readers/writers."""

import re
from typing import Any

import yaml

from notes_sync.infrastructure.sink.obsidian.mapping import DiaryKey, SectionKey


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
    offset = heading_offset(body, SectionKey.TIME_ENTRIES)
    entries = body[offset:].splitlines()[1:] if offset is not None else []
    return any(line.strip() for line in entries)


def heading_offset(body: str, heading: str) -> int | None:
    """Find an actual ATX heading, ignoring quoted text and fenced examples."""
    pattern = re.compile(rf" {{0,3}}{re.escape(heading)}(?:[ \t]+#+)?[ \t]*")
    opening_fence = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
    fence: str | None = None
    fence_size = 0
    comment: str | None = None
    offset = 0
    for line in body.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        match = opening_fence.fullmatch(text)
        if fence is not None:
            if re.fullmatch(rf" {{0,3}}{re.escape(fence)}{{{fence_size},}}[ \t]*", text):
                fence = None
            offset += len(line)
            continue
        if comment is None and match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1][0]
            fence_size = len(match[1])
            offset += len(line)
            continue
        had_comment = comment is not None
        cursor = 0
        while cursor < len(text):
            if comment is not None:
                closing = text.find(comment, cursor)
                if closing < 0:
                    break
                cursor = closing + len(comment)
                comment = None
            else:
                openings = [(text.find(token, cursor), ending, len(token)) for token, ending in (("<!--", "-->"), ("%%", "%%"))]
                openings = [item for item in openings if item[0] >= 0]
                if not openings:
                    break
                opening, comment, width = min(openings)
                had_comment = True
                cursor = opening + width
        if had_comment:
            offset += len(line)
            continue
        if match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1][0]
            fence_size = len(match[1])
        elif pattern.fullmatch(text):
            return offset
        offset += len(line)
    return None
