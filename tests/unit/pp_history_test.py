from __future__ import annotations

from datetime import date

from app.usecases.pp_history import history

DAY = [date(2026, 12, n) for n in range(1, 32)]


def bonus(n: int) -> float:
    return 416.6667 * (1 - 0.9994**n)


def test_every_day_from_the_first_play() -> None:
    rows = [
        (DAY[0], "a", 100.0),
        (DAY[2], "a", 90.0),  # worse than before
        (DAY[2], "b", 200.0),
        (DAY[2], "a", 110.0),
    ]
    start, pp = history(rows, DAY[4])
    first, later = round(100 + bonus(1)), round(200 + 110 * 0.95 + bonus(2))
    assert start == DAY[0]
    assert pp == [first, first, later, later, later]


def test_only_the_last_year() -> None:
    rows = [(date(2025, 1, 1), "a", 100.0), (DAY[0], "b", 50.0)]
    start, pp = history(rows, DAY[1])
    assert len(pp) == 365 and start == date(2025, 12, 3)
    assert pp[0] == round(100 + bonus(1)) and pp[-1] == pp[-2] == round(100 + 47.5 + bonus(2))


def test_no_pp() -> None:
    assert history([], DAY[0]) == (None, [])
