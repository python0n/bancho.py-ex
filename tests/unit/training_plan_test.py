from __future__ import annotations

from datetime import UTC
from datetime import datetime

from app.usecases.training_plan import level_of
from app.usecases.training_plan import tasks_of
from app.usecases.training_plan import training_day


def test_night_belongs_to_the_day_before() -> None:
    # 00:30 in Poland in winter
    day, start = training_day(datetime(2026, 12, 25, 23, 30, tzinfo=UTC))
    assert day == "2026-12-25" and start == datetime(2026, 12, 25, 4, 0, tzinfo=UTC).timestamp()
    assert training_day(datetime(2026, 12, 26, 4, 0, tzinfo=UTC))[0] == "2026-12-26"
    # summer time
    assert training_day(datetime(2026, 7, 1, 2, 59, tzinfo=UTC))[0] == "2026-06-30"
    assert training_day(datetime(2026, 7, 1, 3, 0, tzinfo=UTC))[0] == "2026-07-01"


def test_tasks_from_tips() -> None:
    tips = [
        {"key": "reach", "value": 11.5},
        {"key": "precision", "value": 35},
        {"key": "misses", "value": 4},
        {"key": "regular", "value": 1},
        {"key": "stay", "value": 79},
        {"key": "streams", "value": 165},
        {"key": "newer", "value": 1},
    ]
    tasks = tasks_of(tips)
    assert [t["key"] for t in tasks] == ["reach", "small", "stay", "streams"]
    assert tasks[2]["unit"] == "tries" and tasks[3]["bpm"] == 165


def test_level_is_the_middle_of_clean_passes() -> None:
    def play(stars: float, misses: int) -> dict[str, float]:
        return {"diff": stars, "nmiss": misses, "notes": 500}

    assert level_of([play(4 + i / 10, 0) for i in range(11)] + [play(8, 60)] * 50) == 4.5
    assert level_of([play(5, 60)] * 5) == 5  # no clean ones: all of them
    assert level_of([play(5, 0)] * 4) is None
