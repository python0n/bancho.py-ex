from __future__ import annotations

from datetime import datetime

import pytest

from app.usecases.seasons import end_of


@pytest.mark.parametrize(
    ("start", "end"),
    [
        # a new year in a few days is too soon
        (datetime(2026, 12, 27, 15), datetime(2027, 3, 31, 22)),
        # summer time ends in between
        (datetime(2027, 6, 30, 22), datetime(2027, 9, 30, 22)),
        (datetime(2027, 9, 30, 22), datetime(2027, 12, 31, 23)),
        (datetime(2027, 12, 31, 23), datetime(2028, 3, 31, 22)),
        # the server was off when it should have changed
        (datetime(2027, 4, 3, 10), datetime(2027, 6, 30, 22)),
    ],
)
def test_end_of_a_season(start: datetime, end: datetime) -> None:
    assert end_of(start) == end
