"""Durable fence and recovery evidence for writes with an unknown remote result."""

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path

from notes_sync.core.locking import lock_directory
from notes_sync.infrastructure.sink.notion.mapping import DiaryKey


_DIARY_PROPERTIES = frozenset(DiaryKey)
_PROPERTY_TYPES = frozenset(("number", "select", "status", "rich_text"))
_PLAIN_ANNOTATIONS = {
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "code": False,
    "color": "default",
}


def plain_rich_text(items: object) -> str | None:
    """Extract text from unformatted Notion text fragments."""
    if not isinstance(items, list):
        return None
    contents = []
    for item in items:
        if not isinstance(item, dict) or item.get("type", "text") != "text" or item.get("href"):
            return None
        text = item.get("text", {})
        annotations = item.get("annotations", {})
        if not isinstance(text, dict) or not isinstance(annotations, dict) or text.get("link"):
            return None
        if any(_PLAIN_ANNOTATIONS.get(key) != value for key, value in annotations.items()):
            return None
        content = text.get("content", item.get("plain_text"))
        if not isinstance(content, str) or item.get("plain_text", content) != content:
            return None
        contents.append(content)
    return "".join(contents)


def _formatted_rich_text(items: object) -> list[dict]:
    """Project Notion readback fragments without discarding styling or link targets."""
    if not isinstance(items, list):
        raise ValueError("Invalid Notion rich text")
    fragments = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid Notion rich text fragment")
        kind = item.get("type", "text")
        if kind not in ("text", "mention", "equation"):
            raise ValueError("Unsupported Notion rich text fragment")
        content = item.get(kind)
        annotations = item.get("annotations", {})
        href = item.get("href")
        if not isinstance(content, dict) or not isinstance(annotations, dict):
            raise ValueError("Invalid Notion rich text content or annotations")
        if href is not None and not isinstance(href, str):
            raise ValueError("Invalid Notion rich text link")
        if kind == "text":
            text = content.get("content")
            if not isinstance(text, str) or item.get("plain_text", text) != text:
                raise ValueError("Invalid Notion text content")
            link = content.get("link")
            if link is not None:
                if not isinstance(link, dict) or not isinstance(link.get("url"), str):
                    raise ValueError("Invalid Notion text link")
                if href not in (None, link["url"]):
                    raise ValueError("Conflicting Notion text links")
                href = link["url"]
            content = {"content": text}
        elif kind == "equation" and not isinstance(content.get("expression"), str):
            raise ValueError("Invalid Notion rich text equation")
        elif kind == "mention":
            mention_kind = content.get("type")
            if not isinstance(mention_kind, str) or not isinstance(content.get(mention_kind), dict):
                raise ValueError("Invalid Notion rich text mention")
        fragments.append({
            "type": kind,
            "content": content,
            "annotations": {**_PLAIN_ANNOTATIONS, **annotations},
            "href": href,
        })
    return fragments


def _property_value(
    prop: dict, kind: str, *, allow_newer_values: bool,
) -> str | int | float | list[dict] | None:
    if prop.get("type", kind) != kind:
        raise ValueError("Mismatched Notion property type")
    if kind not in prop:
        raise ValueError("Missing Notion property value")
    value = prop[kind]
    if allow_newer_values and value is None and kind in ("number", "select", "status"):
        return None
    if kind == "number":
        if type(value) is int:
            return value
        if isinstance(value, float) and isfinite(value):
            return int(value) if value.is_integer() else value
    elif kind in ("select", "status") and isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str):
            return name
    elif kind == "rich_text":
        content = plain_rich_text(value)
        if content is not None:
            return content
        if allow_newer_values:
            return _formatted_rich_text(value)
    raise ValueError("Unsupported Notion property value")


def _icon_value(icon: object, *, allow_newer_values: bool) -> str | dict[str, str] | None:
    if icon is None and allow_newer_values:
        return None
    if not isinstance(icon, dict) or not isinstance(kind := icon.get("type"), str):
        raise ValueError("Invalid Notion icon")
    value = icon.get(kind)
    if kind == "external" and isinstance(value, dict) and isinstance(value.get("url"), str):
        return value["url"]
    if not allow_newer_values:
        raise ValueError("Unsupported Notion icon")
    if kind == "emoji" and isinstance(value, str) and value:
        return {"type": kind, "emoji": value}
    if isinstance(value, dict):
        if kind == "custom_emoji" and isinstance(emoji_id := value.get("id"), str) and emoji_id:
            return {"type": kind, "id": emoji_id}
        if kind == "icon":
            name, color = value.get("name"), value.get("color", "gray")
            if isinstance(name, str) and name and isinstance(color, str) and color:
                return {"type": kind, "name": name, "color": color}
    # Hosted files expose temporary URLs rather than stable asset identifiers.
    raise ValueError("Unsupported Notion icon")


def _patch_fingerprint(
    document: dict, scope: dict, includes_icon: bool, *, allow_newer_values: bool = False,
) -> str | None:
    """Compare values across request/response shapes without retaining the payload."""
    properties = document.get("properties")
    if not isinstance(properties, dict):
        return None
    values: dict = {}
    for name, kind in scope.items():
        prop = properties.get(name)
        if name not in _DIARY_PROPERTIES or not isinstance(kind, str) or kind not in _PROPERTY_TYPES:
            return None
        if not isinstance(prop, dict):
            return None
        try:
            values[name] = _property_value(prop, kind, allow_newer_values=allow_newer_values)
        except ValueError:
            return None
    projection: dict = {"properties": values}
    if includes_icon:
        try:
            projection["icon"] = _icon_value(document["icon"], allow_newer_values=allow_newer_values)
        except (KeyError, ValueError):
            return None
    try:
        payload = json.dumps(projection, sort_keys=True, allow_nan=False).encode("utf-8")
    except ValueError:
        return None
    return hashlib.sha256(payload).hexdigest()


def patch_expectation(body: dict) -> dict | None:
    """Record the fixed property scope and value digest for an acknowledged PATCH."""
    properties = body["properties"]
    includes_icon = "icon" in body
    if not properties and not includes_icon:
        return None
    scope = {name: next(iter(prop)) for name, prop in properties.items()}
    fingerprint = _patch_fingerprint(body, scope, includes_icon)
    if fingerprint is None:
        return None
    return {"properties": scope, "includes_icon": includes_icon, "sha256": fingerprint}


def matches_patch_expectation(page: dict, expectation: object) -> bool:
    expected = expectation.get("sha256") if isinstance(expectation, dict) else None
    return isinstance(expected, str) and patch_projection_fingerprint(page, expectation) == expected


def patch_projection_fingerprint(
    page: dict, expectation: object, *, allow_newer_values: bool = False,
) -> str | None:
    if not isinstance(expectation, dict):
        return None
    scope = expectation.get("properties")
    includes_icon = expectation.get("includes_icon")
    if not isinstance(scope, dict) or not isinstance(includes_icon, bool) or not (scope or includes_icon):
        return None
    return _patch_fingerprint(page, scope, includes_icon, allow_newer_values=allow_newer_values)


def page_version(value: object) -> datetime | None:
    """Normalize a Notion last_edited_time, requiring an explicit timezone."""
    if not isinstance(value, str):
        return None
    try:
        version = datetime.fromisoformat(value)
        return version.astimezone(timezone.utc) if version.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def pending_path(key: str) -> Path:
    name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"
    return lock_directory() / "pending" / name


def load_pending(path: Path) -> dict | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise RuntimeError(f"Notion write result requires reconciliation: {path}") from error
    try:
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            contents = stream.read(16_385)
        if len(contents) > 16_384:
            raise ValueError("Pending write record is too large")
        record = json.loads(contents)
        if not isinstance(record, dict):
            raise ValueError("Pending write record is invalid")
        return record
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Notion write result requires reconciliation: {path}") from error


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def prepare_pending(
    key: str, method: str, url: str, payload: bytes, *, data_source_id: str | None = None
) -> Path:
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
    if data_source_id is not None:
        record["data_source_id"] = data_source_id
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


def record_pending_response(path: Path, evidence: dict) -> dict:
    """Add tracking evidence while keeping the original fence if saving fails."""
    record = load_pending(path)
    if record is None:
        raise RuntimeError(f"Notion pending write is missing: {path}")
    record["response"] = evidence
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return record


def clear_pending(path: Path) -> None:
    path.unlink()
    _sync_directory(path.parent)
