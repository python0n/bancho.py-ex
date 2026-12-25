from __future__ import annotations

import time

from app.usecases.training import valid_measure
from app.usecases.training import valid_play
from app.usecases.training import valid_playcounts

GROUP = "10 1 9 -0.500 2.250 0.125 3 900 2"


def test_measures_of_real_plays() -> None:
    assert valid_measure(";;;;;;;;")
    assert valid_measure(f"{GROUP};;{GROUP};;;;;;")


def test_wrong_measures() -> None:
    for text in (
        "",
        GROUP,
        f"{GROUP};;;;;;;;;",
        "10 1 9;;;;;;;;",
        "nan 1 9 0 0 0 0 0 0;;;;;;;;",
        "1e3 1 999 0 0 0 0 0 0;;;;;;;;",
        "10 1 8 0 0 0 0 0 0;;;;;;;;",  # a note is hit or missed
        "10 0 10 11 0 0 0 0 0;;;;;;;;",  # further than the edge of the circle
        "10 0 10 0 0 0 0 9000000 0;;;;;;;;",
        "-1 0 -1 0 0 0 0 0 0;;;;;;;;",
    ):
        assert not valid_measure(text), text


def test_dates() -> None:
    def play(at: float) -> bool:
        return valid_play(
            {
                "replay": "0" * 32,
                "map_md5": "1" * 32,
                "played_at": int(at),
                "score": 1,
                "max_combo": 1,
                "misses": 0,
                "data": None,
            },
        )

    assert play(time.time())
    assert not play(0) and not play(time.time() + 10 * 86400)


def test_playcounts() -> None:
    assert valid_playcounts({})
    assert valid_playcounts({"2024-02": 300, time.strftime("%Y-%m"): 0})
    for wrong in ({"2024-13": 1}, {"2024-2": 1}, {"2001-01": 1}, {"2099-01": 1}, {"2024-02": -1}, {"2024-02": 10**6}):
        assert not valid_playcounts(wrong), wrong
