"""Business protection shared by every diary writer, including maintenance."""


def is_archived(status: str | None) -> bool:
    return bool(status and status.strip().casefold() == "archived")


def monotonic_steps(current: int | None, incoming: int | None) -> int | None:
    """Keep an existing count when a source is absent or reports a lower count."""
    for value in (current, incoming):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ValueError("Steps must be a non-negative integer")
    if incoming is None:
        return current
    return max(current, incoming) if current is not None else incoming
