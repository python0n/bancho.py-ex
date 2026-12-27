from __future__ import annotations

from datetime import UTC
from datetime import datetime

from app.usecases import training_plan
from app.usecases.training_plan import level_of
from app.usecases.training_plan import page_of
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


def test_other_maps_do_not_come_twice() -> None:
    maps = [{"id": i, "set_id": i // 2} for i in range(26)]  # 13 sets
    pages = [[row["set_id"] for row in page_of(maps, "day", page)] for page in range(4)]
    assert [len(page) for page in pages] == [5, 5, 5, 5]
    assert len(set(pages[0] + pages[1])) == 10 and set(sum(pages[:3], [])) == set(range(13))
    assert pages[3] == pages[0]
    # a map less leaves the others where they were
    gone = pages[0][0]
    left = page_of([row for row in maps if row["set_id"] != gone], "day", 0)
    assert [row["set_id"] for row in left] == [*pages[0][1:], pages[1][0]]
    assert len(page_of(maps[:6], "day", 7)) == 3
    assert page_of([], "day", 1) == []
    # farther ones after all of the near ones
    more = maps + [{"id": i, "set_id": i, "group": 1} for i in range(100, 130)]
    assert [row["set_id"] for row in page_of(more, "day", 1)] == pages[1]
    assert {row["set_id"] for row in page_of(more, "day", 2)} > set(range(13)) - set(pages[0] + pages[1])


def test_shown_stars_match_the_maps_of_small_circles() -> None:
    low, high = training_plan.STARS["small"]
    shown = training_plan.shown_stars("small", 5.0)
    assert 5.0 + low <= shown <= 5.0 + high
    assert training_plan.shown_stars("reach", 5.0) == 5.0
    assert training_plan.shown_stars("small", 1.2) == 1.0
