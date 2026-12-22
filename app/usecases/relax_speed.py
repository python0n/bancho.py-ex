"""pp of osu!relax at a speed of its own (NC at 1.25x and so on, only in lazer).

The formula for relax in akatsuki-pp does not know clock_rate: it always takes
1.5x for DT and 0.75x for HT. So the map is changed instead: its times are
stretched, which together with the speed of the mod gives the speed of the play.
"""

from __future__ import annotations

from functools import lru_cache
from os import stat

from app.constants.mods import Mods

# lowest, middle and highest AR/OD in ms (0, 5 and 10)
_AR_MS = (1800.0, 1200.0, 450.0)
_OD_MS = (80.0, 50.0, 20.0)


def mod_speed(mods: int) -> float:
    if mods & (Mods.DOUBLETIME | Mods.NIGHTCORE):
        return 1.5
    return 0.75 if mods & Mods.HALFTIME else 1.0


def _stretched(value: float, ms: tuple[float, float, float], stretch: float) -> float:
    """AR or OD whose time in ms is `stretch` times longer than the one of `value`."""
    low, mid, high = ms
    if value > 5:
        time = mid + (high - mid) * (value - 5) / 5
    else:
        time = mid - (mid - low) * (5 - value) / 5
    time *= stretch
    if time < mid:
        return 5 + (mid - time) / (mid - high) * 5
    return 5 - (time - mid) / (low - mid) * 5


@lru_cache(maxsize=64)
def _stretched_map(path: str, _mtime: float, stretch: float) -> tuple[str, dict[str, float]]:
    """The .osu file with other times, and its difficulty settings."""
    settings = {"HPDrainRate": 5.0, "CircleSize": 5.0, "OverallDifficulty": 5.0}
    out: list[str] = []
    section = ""
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            if line.startswith("["):
                section = line.strip()
            elif section == "[Difficulty]" and ":" in line:
                key, _, value = line.partition(":")
                try:
                    settings[key.strip()] = float(value)
                except ValueError:
                    pass
            elif section in ("[TimingPoints]", "[HitObjects]") and line.count(",") >= 1:
                parts = line.split(",")
                try:
                    if section == "[TimingPoints]":
                        parts[0] = repr(float(parts[0]) * stretch)
                        if float(parts[1]) > 0:  # negative: slider velocity, not a time
                            parts[1] = repr(float(parts[1]) * stretch)
                    else:
                        parts[2] = repr(float(parts[2]) * stretch)
                        if int(parts[3]) & 8:  # spinner: when it ends
                            parts[5] = repr(float(parts[5]) * stretch)
                except (ValueError, IndexError):
                    pass
                line = ",".join(parts)
            out.append(line)
    settings.setdefault("ApproachRate", settings["OverallDifficulty"])  # old maps have no AR
    return "\n".join(out), settings


def needs_other_map(mode: int, mods: int, speed: float | None) -> bool:
    return bool(mode == 0 and mods & Mods.RELAX and speed and speed != mod_speed(mods))


def relax_at_speed(path: str, mods: int, speed: float) -> tuple[dict[str, object], int, float]:
    """What to give akatsuki-pp: arguments for Beatmap, mods, and a multiplier for pp."""
    content, base = _stretched_map(path, stat(path).st_mtime, mod_speed(mods) / speed)
    stretch = mod_speed(mods) / speed
    ar, od, cs, hp = (base[k] for k in ("ApproachRate", "OverallDifficulty", "CircleSize", "HPDrainRate"))
    bonus = 1.0
    if mods & Mods.HARDROCK:
        # the library keeps AR and OD at 10 or less with HR, so HR is counted here
        ar, od, hp = (min(v * 1.4, 10.0) for v in (ar, od, hp))
        cs = min(cs * 1.3, 10.0)
        mods &= ~Mods.HARDROCK
        if mods & (Mods.DOUBLETIME | Mods.NIGHTCORE):
            bonus = 1.025
    halved = 2.0 if mods & Mods.EASY else 1.0  # the library halves them itself with EZ
    return (
        {
            "content": content,
            "ar": _stretched(ar / halved, _AR_MS, stretch) * halved,
            "od": _stretched(od / halved, _OD_MS, stretch) * halved,
            "cs": cs,
            "hp": hp,
        },
        int(mods),
        bonus,
    )
