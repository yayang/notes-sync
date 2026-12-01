from datetime import date

from notes_sync.infrastructure.sources.toggl.source_trans import (
    TogglSourceTransformer,
)


def test_toggl_transformer_aggregation():
    transformer = TogglSourceTransformer()
    raw_data = [
        {
            "start": "2025-12-15T10:00:00Z",
            "stop": "2025-12-15T12:00:00Z",
            "duration": 7200,
            "description": "Work Task 1",
            "client_name": "Work",
            "project_name": "Development",
            "tags": ["Work"],
        },
        {
            "start": "2025-12-15T14:00:00Z",
            "stop": "2025-12-15T15:00:00Z",
            "duration": 3600,
            "description": "Work Task 2",
            "client_name": "Work",
            "project_name": "Job",
            "tags": ["Work"],
        },
        {
            "start": "2025-12-16T08:00:00Z",
            "stop": "2025-12-16T09:00:00Z",
            "duration": 3600,
            "description": "New Year Task",
            "tags": ["Life"],
        },
    ]

    result = transformer.to_internal_model(raw_data)

    assert len(result) == 2
    assert date(2025, 12, 15) in result
    assert date(2025, 12, 16) in result

    # Check 2025-12-15 entries
    day1 = result[date(2025, 12, 15)]
    assert len(day1.time_entries) == 2
    assert day1.time_entries[0].duration == 7200
    assert day1.time_entries[1].content == "Work Task 2"
    assert day1.time_entries[1].category == "Work"
    assert day1.time_entries[1].sub_category == "Job"


def test_null_tags_are_empty_but_invalid_tags_are_rejected():
    import pytest
    from pydantic import ValidationError
    row = {"start": "2025-12-15T01:00:00Z", "stop": "2025-12-15T02:00:00Z", "tags": None}
    diary = next(iter(TogglSourceTransformer().to_internal_model([row]).values()))
    assert diary.time_entries[0].tags == []
    with pytest.raises(ValidationError):
        TogglSourceTransformer().to_internal_model([{**row, "tags": ""}])


def test_multiday_and_midnight_entries_have_one_positive_slice_per_day():
    from .test_source import local_timezone
    row = {"start": "2026-01-01T23:00:00Z", "stop": "2026-01-04T07:00:00Z"}
    with local_timezone("UTC"):
        mapping = TogglSourceTransformer().to_internal_model([row])
        assert [diary.time_entries[0].duration for diary in mapping.values()] == [3600, 86400, 86400, 25200]
        midnight = TogglSourceTransformer().to_internal_model([{**row, "stop": "2026-01-02T00:00:00Z"}])
    assert list(midnight) == [date(2026, 1, 1)]


def test_duration_only_has_an_end_and_running_timer_is_not_completed():
    from .test_source import local_timezone
    row = {"start": "2026-01-01T23:00:00Z", "stop": None, "duration": 7200}
    with local_timezone("UTC"):
        mapping = TogglSourceTransformer().to_internal_model([row])
        assert [diary.time_entries[0].duration for diary in mapping.values()] == [3600, 3600]
        assert TogglSourceTransformer().to_internal_model([{**row, "duration": -1}]) == {}
