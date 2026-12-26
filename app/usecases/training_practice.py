"""Practice of a chosen skill in the training center: levels of the player in every skill and maps for it, with mods."""

from __future__ import annotations

import json
import random
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import app.state
from app.constants.mods import Mods
from app.usecases.map_skills import BITS
from app.usecases.map_skills import SKILLS
from app.usecases.training_plan import FIELDS
from app.usecases.training_plan import MAPS
from app.usecases.training_plan import USUAL_LEVEL
from app.usecases.training_plan import WITHOUT
from app.usecases.training_plan import training_day

# how hard a map is depends on these; Hidden does not change the stars
SPEED_AND_SIZE = Mods.EASY | Mods.HARDROCK | Mods.DOUBLETIME
STARS = {
    "": "m.diff", "EZ": "k.stars_ez", "HR": "k.stars_hr", "DT": "k.stars_dt", "EZDT": "k.stars_ezdt",
    "HRDT": "k.stars_hrdt",
}
FAST = 1.5  # Double Time

# trained by the speed of notes more than by stars
BY_SPEED = ("streams", "speed", "bursts")
TAPPED = BITS["streams"] | BITS["speed"] | BITS["bursts"]
SPEED_ABOVE = 10  # BPM over streams the player holds
BPM_STEP = 5
STARS_STEP = 0.3
USUAL_BPM = 140

LAST = 60  # clean passes the level is taken from
ENOUGH = 5
SURE = 8  # to say that a skill is behind the others
BEHIND = 0.2
NEW_MODS = {"EZ": 0.3, "HR": 0.3, "DT": 0.3, "EZDT": 0.4, "HRDT": 0.5}
NEW_SKILL = 0.3
NEW_HIDDEN = 0.2


def group_of(mods: Mods) -> str:
    """The key of STARS for these mods."""
    return "".join(
        name for name, mod in (("EZ", Mods.EASY), ("HR", Mods.HARDROCK), ("DT", Mods.DOUBLETIME)) if mods & mod
    )


def _middle(values: Sequence[float]) -> float | None:
    return sorted(values)[len(values) // 2] if len(values) >= ENOUGH else None


def clean(plays: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [play for play in plays if play["nmiss"] <= 0.02 * play["notes"]]


def level_in(plays: Sequence[Mapping[str, Any]], *, hidden: bool, skill: str | None = None) -> float | None:
    """Stars the player handles, from clean passes with one group of mods, the newest first."""
    chosen = [p for p in plays if skill is None or p["skills"] & BITS[skill]]
    if hidden:
        level = _middle([p["stars"] for p in chosen if p["mods"] & Mods.HIDDEN][:LAST])
        if level is not None:
            return level
    level = _middle([p["stars"] for p in chosen][:LAST])
    return level - NEW_HIDDEN if hidden and level is not None else level


def bpm_of(plays: Sequence[Mapping[str, Any]]) -> int | None:
    """Speed of streams the player holds, from clean passes of maps with many of them."""
    bpm = _middle([p["bpm"] for p in plays if p["skills"] & TAPPED and p["stream_share"] >= 0.15][:LAST])
    return None if bpm is None else round(bpm)


def weakest(levels: Mapping[str, tuple[float | None, int]], overall: float | None) -> str | None:
    """The skill which is the farthest behind the player's level, when there is one."""
    if overall is None:
        return None
    behind = {k: overall - level for k, (level, plays) in levels.items() if level is not None and plays >= SURE}
    skill = max(behind, key=lambda k: behind[k], default=None)
    return skill if skill is not None and behind[skill] >= BEHIND else None


async def _plays(user_id: int) -> list[dict[str, Any]]:
    """Passes of the last year with the stars and the speed they had with their mods."""
    rows = await app.state.services.database.fetch_all(
        "SELECT s.mods, s.nmiss, s.n300 + s.n100 + s.n50 + s.nmiss AS notes, m.diff, "
        "COALESCE(k.skills, 0) AS skills, COALESCE(k.stream_bpm, 0) AS stream_bpm, "
        "COALESCE(k.stream_share, 0) AS stream_share, "
        "k.stars_ez AS EZ, k.stars_hr AS HR, k.stars_dt AS DT, k.stars_ezdt AS EZDT, k.stars_hrdt AS HRDT "
        "FROM scores s JOIN maps m ON m.md5 = s.map_md5 LEFT JOIN map_skills k ON k.map_id = m.id "
        "WHERE s.userid = :user_id AND s.mode = 0 AND m.mode = 0 AND s.status > 0 AND (s.mods & :without) = 0 "
        "AND s.play_time > NOW() - INTERVAL 400 DAY ORDER BY s.id DESC LIMIT 4000",
        {"user_id": user_id, "without": int(WITHOUT | Mods.HALFTIME)},
    )
    plays = []
    for row in rows:
        play = dict(row)
        play["group"] = group_of(Mods(play["mods"]))
        play["stars"] = play[play["group"]] if play["group"] else play["diff"]
        if play["stars"] is None:
            continue
        play["bpm"] = play["stream_bpm"] * (FAST if play["mods"] & Mods.DOUBLETIME else 1)
        plays.append(play)
    return plays


async def _today(user_id: int, since: int) -> dict[str, int]:
    """Minutes on maps of every skill since the day started. Failed and left plays count, pauses do not."""
    minutes = dict.fromkeys(SKILLS, 0.0)
    for row in await app.state.services.database.fetch_all(
        "SELECT k.skills, SUM(LEAST(s.time_elapsed / 1000, m.total_length)) / 60 AS minutes FROM scores s "
        "JOIN maps m ON m.md5 = s.map_md5 JOIN map_skills k ON k.map_id = m.id "
        "WHERE s.userid = :user_id AND s.mode = 0 AND s.play_time >= FROM_UNIXTIME(:since) GROUP BY k.skills",
        {"user_id": user_id, "since": since},
    ):
        for skill in SKILLS:
            if row["skills"] & BITS[skill]:
                minutes[skill] += float(row["minutes"] or 0)
    return {skill: int(done) for skill, done in minutes.items()}


async def _maps(
    skill: str, group: str, stars: float, bpm: int | None, pick: random.Random,
) -> list[dict[str, Any]]:
    fast = FAST if "DT" in group else 1.0
    size = 1.3 if "HR" in group else 0.5 if "EZ" in group else 1.0
    kind = "(k.skills & :bits) <> 0"
    values: dict[str, Any] = {"bits": BITS[skill], "fast": fast}
    low, high = 0.5, 0.3
    if bpm is not None:
        # fast streams and bursts train speed too, whether somebody called them so or not
        if skill == "speed":
            values["bits"] = TAPPED
        kind += " AND k.stream_bpm * :fast BETWEEN :bpm_from AND :bpm_to"
        low, high = 1.3, 0.5
    rows: list[Any] = []
    for wider in (0.0, 0.4, 0.9, 1.5):
        values |= {"low": stars - low - wider, "high": stars + high + wider / 2}
        if bpm is not None:
            values |= {"bpm_from": bpm - 6 - 10 * wider, "bpm_to": bpm + 6 + 6 * wider}
        rows = await app.state.services.database.fetch_all(
            f"SELECT {FIELDS}, k.stream_bpm, {STARS[group]} AS stars FROM map_skills k JOIN maps m ON m.id = k.map_id "
            f"WHERE {kind} AND m.mode = 0 AND m.status IN (2, 3, 5) AND {STARS[group]} BETWEEN :low AND :high "
            "AND m.total_length / :fast BETWEEN 40 AND 270",
            values,
        )
        if len({row["set_id"] for row in rows}) >= 3 * MAPS:
            break
    found = [dict(row) for row in rows]
    pick.shuffle(found)
    chosen: dict[int, dict[str, Any]] = {}
    for row in found:
        chosen.setdefault(row["set_id"], row)
        if len(chosen) == MAPS:
            break
    for row in chosen.values():
        streams = row.pop("stream_bpm")
        row["diff"] = round(row.pop("stars"), 2)
        row["bpm"] = round((streams if bpm is not None else row["bpm"]) * fast)
        row["cs"] = round(min(10.0, row["cs"] * size), 1)
        row["total_length"] = round(row["total_length"] / fast)
    return sorted(chosen.values(), key=lambda row: row["bpm"] if bpm is not None else row["diff"])


async def practice(
    user_id: int, *, skill: str | None, mods: Mods, harder: int, seed: int, now: datetime,
) -> dict[str, object]:
    """`harder`: steps of 0.3 stars, or of 5 BPM where speed matters. `seed`: another one gives other maps."""
    day, since = training_day(now)
    group, hidden = group_of(mods), bool(mods & Mods.HIDDEN)
    plays = await _plays(user_id)
    passes = clean(plays)
    same = [play for play in passes if play["group"] == group]
    minutes = await _today(user_id, since)

    overall = level_in(same, hidden=hidden)
    levels = {
        key: (level_in(same, hidden=hidden, skill=key), sum(1 for p in same if p["skills"] & BITS[key]))
        for key in SKILLS
    }
    answer: dict[str, object] = {
        "level": None if overall is None else round(overall, 2),
        "weakest": weakest(levels, overall),
        "skills": [
            {
                "key": key, "level": None if levels[key][0] is None else round(levels[key][0], 2),
                "plays": levels[key][1], "minutes": minutes[key],
            }
            for key in SKILLS
        ],
        "chosen": None,
    }
    if skill is None:
        return answer

    stars = levels[skill][0]
    if stars is None:
        # nothing to go by: from what the player does best know, a bit lower
        stars = overall
        if stars is None:
            usual = level_in([play for play in passes if not play["group"]], hidden=False)
            stars = (usual or USUAL_LEVEL) - NEW_MODS.get(group, 0.0)
        stars -= NEW_SKILL
    bpm = None
    if skill in BY_SPEED:
        data = await app.state.services.database.fetch_val(
            "SELECT data FROM training_profiles WHERE user_id = :id", {"id": user_id},
        )
        # replays say it best, the kind of maps the rest
        held = (json.loads(data).get("cleanBpm") if data else None) or bpm_of(passes) or USUAL_BPM
        bpm = max(80, int(held) + (SPEED_ABOVE if skill == "speed" else 0) + BPM_STEP * harder)
        stars += 0.1 * harder
    else:
        stars += STARS_STEP * harder
    stars = max(1.0, stars)
    pick = random.Random(f"{user_id} {day} {skill} {int(mods)} {seed}")
    answer["chosen"] = {
        "skill": skill, "stars": round(stars, 1), "bpm": bpm, "maps": await _maps(skill, group, stars, bpm, pick),
    }
    return answer
