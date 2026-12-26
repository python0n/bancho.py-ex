from __future__ import annotations

from typing import Any

from app.constants.mods import Mods
from app.usecases.map_skills import BITS
from app.usecases.map_skills import fast_notes
from app.usecases.map_skills import of_map
from app.usecases.training_practice import bpm_of
from app.usecases.training_practice import clean
from app.usecases.training_practice import group_of
from app.usecases.training_practice import level_in
from app.usecases.training_practice import weakest


def test_skills_come_from_votes_first() -> None:
    assert of_map({"tech/aim control", "reading/overlaps", "style/clean"}, "stream", 4) == BITS["control"] | BITS["reading"]
    assert of_map((), "stream", 4) == BITS["streams"]
    assert of_map((), "tech", 6) == BITS["precision"]
    assert of_map((), None, 4) == 0


def test_votes_for_everything_say_nothing() -> None:
    everything = {
        "jumps/wide", "streams/flow aim", "tech/aim control", "streams/stamina", "streams/bursts", "tech/finger control", "skillset/alt",
        "skillset/tech",
    }
    assert of_map(everything, "jump", 4) == 0
    assert of_map(everything, None, 6) == BITS["precision"]
    assert of_map({"streams/stamina", *(f"style/{i}" for i in range(40))}, "burst", 4) == 0


def notes(*groups: tuple[int, int, int]) -> str:
    """(how many, ms between them, px between them), a second of rest after each"""
    lines, time = [], 1000
    for count, gap, step in groups:
        for i in range(count):
            lines.append(f"{(100 + i * step) % 512},192,{time},1,0,0:0:0:0:")
            time += gap
        time += 1000
    return "osu file format v14\n[TimingPoints]\n0,300,4,2,0,40,1,0\n[HitObjects]\n" + "\n".join(lines)


def test_speed_of_streams() -> None:
    assert fast_notes(notes((40, 75, 20), (10, 60, 20), (20, 300, 20))) == (200, round(50 / 70, 3))
    # jumps at 1/2 of a fast song are not a stream
    assert fast_notes(notes((40, 120, 200))) == (0, 0.0)
    assert fast_notes(notes((3, 83, 20), (3, 83, 20), (3, 83, 20), (3, 83, 20)))[0] == 181  # only bursts
    assert fast_notes("[HitObjects]\n256,192,500,12,0,900\n") == (0, 0.0)


def play(stars: float, mods: int = 0, skills: int = 0, misses: int = 0, bpm: float = 0) -> dict[str, Any]:
    return {
        "stars": stars, "mods": mods, "skills": skills, "nmiss": misses, "notes": 500, "bpm": bpm, "stream_share": 0.5,
    }


def test_level_in_a_skill() -> None:
    plays = [play(5 + i / 10, skills=BITS["tech"]) for i in range(5)] + [play(7)] * 6 + [play(9, misses=50)] * 9
    passes = clean(plays)
    assert level_in(passes, hidden=False, skill="tech") == 5.2
    assert level_in(passes, hidden=False) == 7
    assert level_in(passes, hidden=False, skill="alt") is None
    # never with Hidden: a bit lower, and from those plays as soon as there are enough
    assert level_in(passes, hidden=True) == 6.8
    assert level_in(passes + [play(6, mods=int(Mods.HIDDEN))] * 5, hidden=True) == 6


def test_what_is_behind() -> None:
    assert weakest({"tech": (5.0, 20), "alt": (4.0, 6), "jumps": (6.1, 90)}, 6.0) == "tech"
    assert weakest({"tech": (5.9, 20)}, 6.0) is None
    assert weakest({"tech": (5.0, 20)}, None) is None


def test_groups_and_speed() -> None:
    assert group_of(Mods.HIDDEN | Mods.NIGHTCORE | Mods.DOUBLETIME | Mods.HARDROCK) == "HRDT"
    assert group_of(Mods.HIDDEN) == ""
    assert bpm_of([play(5, skills=BITS["streams"], bpm=b) for b in (170, 180, 190, 200, 210)]) == 190
    assert bpm_of([play(5, bpm=200)] * 9) is None
