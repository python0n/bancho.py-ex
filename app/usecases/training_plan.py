"""What to play today in the training center: tasks from the tips of the website, with maps.

A task is done after enough minutes on maps of its kind, whichever of them were played, or when
the player ticks it (plays on another server are not known here).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import datetime
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

import app.state
from app.constants.mods import Mods

# a session after midnight still belongs to the evening before
DAY_STARTS = timedelta(hours=5)
ZONE = ZoneInfo("Europe/Warsaw")

MAPS = 5
TRIES = 5
MINUTES = {"reach": 10, "small": 15, "streams": 10}
USUAL_LEVEL = 4.0
OTHER_SPEED_OR_SIZE = Mods.EASY | Mods.HARDROCK | Mods.DOUBLETIME | Mods.NIGHTCORE | Mods.HALFTIME
WITHOUT = Mods.RELAX | Mods.AUTOPILOT

# stars from the level of the player: from, to
STARS = {"reach": (-0.6, 0.2), "small": (-1.2, -0.3), "streams": (-0.9, 0.3)}

FIELDS = "m.id, m.set_id, m.artist, m.title, m.version, m.creator, m.diff, m.bpm, m.cs, m.ar, m.total_length"


def training_day(now: datetime) -> tuple[str, int]:
    """(the day, unix time when it started)"""
    day = (now.astimezone(ZONE) - DAY_STARTS).date()
    start = datetime(day.year, day.month, day.day, tzinfo=ZONE) + DAY_STARTS
    return day.isoformat(), int(start.timestamp())


def tasks_of(tips: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The tips which can be played, in their order; two of them can lead to the same exercise."""
    tasks: list[dict[str, Any]] = []
    for tip in tips:
        key = {"reach": "reach", "precision": "small", "misses": "small", "stay": "stay", "streams": "streams"}.get(
            tip["key"],
        )
        if key is None or any(t["key"] == key for t in tasks):
            continue
        task: dict[str, Any] = {"key": key, "unit": "tries" if key == "stay" else "minutes"}
        task["goal"] = TRIES if key == "stay" else MINUTES[key]
        if key == "streams":
            task["bpm"] = int(tip["value"])
        tasks.append(task)
    return tasks


def level_of(plays: Sequence[Mapping[str, Any]]) -> float | None:
    """Stars the player handles: the middle of their clean passes."""
    clean = sorted(p["diff"] for p in plays if p["nmiss"] <= 0.02 * p["notes"])
    if len(clean) < 10:
        clean = sorted(p["diff"] for p in plays)
    return clean[len(clean) // 2] if len(clean) >= 5 else None


def _kind(task: Mapping[str, Any], values: dict[str, Any], *, maps: bool = False) -> str:
    """The maps of a task in SQL, without the difficulty. `maps`: those to propose, faster ones count as well."""
    if task["key"] == "reach":
        return "st.style = 'jump' AND m.cs < 4.5"
    if task["key"] == "small":
        return "st.style <> 'stream' AND m.cs BETWEEN 4.5 AND 5.5"
    values |= {"bpm_from": task["bpm"] - 25, "bpm_to": task["bpm"] + (6 if maps else 60)}
    return "st.style = 'stream' AND COALESCE(NULLIF(k.stream_bpm, 0), m.bpm) BETWEEN :bpm_from AND :bpm_to"


def page_of(maps: Sequence[Mapping[str, Any]], order: str, page: int) -> list[dict[str, Any]]:
    """Maps number `page` of a mixed list, one difficulty of a set. Nothing comes twice before the list is over,
    and a map which joins or leaves the list does not mix the others. Those from a later group come later."""
    chosen: dict[int, dict[str, Any]] = {}
    for row in sorted(
        maps, key=lambda row: (row.get("group", 0), hashlib.md5(f"{order} {row['id']}".encode()).digest()),
    ):
        chosen.setdefault(row["set_id"], {key: value for key, value in row.items() if key != "group"})
    mixed = list(chosen.values())
    if len(mixed) <= MAPS:
        return mixed
    start = page % -(-len(mixed) // MAPS) * MAPS
    # the last page is filled from the beginning
    return (mixed[start:] + mixed)[:MAPS]


def enough(maps: Sequence[Mapping[str, Any]], page: int) -> bool:
    return len({row["set_id"] for row in maps}) >= max(3, page + 1) * MAPS


def shown_stars(key: str, stars: float) -> float:
    """Stars written above the maps. Small circles are practised on easier maps than the level of the player."""
    low, high = STARS["small"] if key == "small" else (0.0, 0.0)
    return round(max(1.0, stars + (low + high) / 2), 1)


async def player_level(user_id: int, *, before: int = 2_147_483_647) -> float | None:
    """`before`: unix time, only from the plays up to it."""
    for days in (90, 400):
        rows = await app.state.services.database.fetch_all(
            "SELECT m.diff, s.nmiss, s.n300 + s.n100 + s.n50 + s.nmiss AS notes "
            "FROM scores s JOIN maps m ON m.md5 = s.map_md5 WHERE s.userid = :user_id AND s.mode = 0 "
            "AND s.status > 0 AND (s.mods & :mods) = 0 AND s.play_time > NOW() - INTERVAL :days DAY "
            "AND s.play_time < FROM_UNIXTIME(:before) "
            "ORDER BY s.id DESC LIMIT 300",
            {"user_id": user_id, "mods": int(OTHER_SPEED_OR_SIZE | WITHOUT), "days": days, "before": before},
        )
        if (level := level_of(rows)) is not None:
            return level
    return None


async def _maps(
    user_id: int, task: Mapping[str, Any], level: float, *, since: int, order: str, page: int,
) -> list[dict[str, Any]]:
    database = app.state.services.database
    if task["key"] == "stay":
        # left after a try or two without a pass; the tries of today do not take a map off the list
        found = await database.fetch_all(
            f"SELECT {FIELDS} FROM scores s JOIN maps m ON m.md5 = s.map_md5 WHERE s.userid = :user_id "
            "AND s.mode = 0 AND m.mode = 0 AND m.status > 0 AND m.diff <= :stars AND m.total_length BETWEEN 30 AND 300 "
            "AND s.play_time > NOW() - INTERVAL 60 DAY AND s.play_time < FROM_UNIXTIME(:since) "
            "GROUP BY m.id HAVING MAX(s.status) = 0 AND COUNT(*) <= 2",
            {"user_id": user_id, "stars": level + 0.8, "since": since},
        )
        rows = [dict(row) for row in found]
    else:
        rows = []
        low, high = STARS[task["key"]]
        # farther from the level when there are too few maps of this kind
        for group, wider in enumerate((0.0, 0.4, 0.9, 1.5)):
            values: dict[str, Any] = {"low": level + low - wider, "high": level + high + wider / 2}
            kind = _kind(task, values, maps=True)
            found = await database.fetch_all(
                f"SELECT {FIELDS} FROM sh_map_style st JOIN maps m ON m.id = st.map_id "
                f"LEFT JOIN map_skills k ON k.map_id = m.id WHERE {kind} "
                "AND m.mode = 0 AND m.status IN (2, 3, 5) AND m.diff BETWEEN :low AND :high "
                "AND m.total_length BETWEEN 45 AND 270",
                values,
            )
            known = {row["id"] for row in rows}
            rows += [dict(row) | {"group": group} for row in found if row["id"] not in known]
            if enough(rows, page):
                break
    return sorted(page_of(rows, order, page), key=lambda row: row["diff"])


async def _done(user_id: int, task: Mapping[str, Any], since: int) -> int:
    """Minutes or tries of this task since the day started."""
    database = app.state.services.database
    values: dict[str, Any] = {"user_id": user_id, "since": since}
    today = "s.userid = :user_id AND s.mode = 0 AND s.play_time >= FROM_UNIXTIME(:since)"
    if task["key"] == "stay":
        return int(
            await database.fetch_val(
                "SELECT COALESCE(MAX(n), 0) FROM (SELECT COUNT(*) AS n FROM scores s "
                f"WHERE {today} GROUP BY s.map_md5) t",
                values,
            ),
        )
    kind = _kind(task, values)
    if task["key"] == "small":
        kind = f"({kind} OR (s.mods & {int(Mods.HARDROCK)} AND st.style <> 'stream' AND m.cs * 1.3 BETWEEN 4.5 AND 5.5))"
    seconds = await database.fetch_val(
        # pauses do not count; failed and left plays do
        "SELECT COALESCE(SUM(LEAST(s.time_elapsed / 1000, m.total_length)), 0) FROM scores s "
        f"JOIN maps m ON m.md5 = s.map_md5 JOIN sh_map_style st ON st.map_id = m.id "
        f"LEFT JOIN map_skills k ON k.map_id = m.id WHERE {today} AND {kind}",
        values,
    )
    return int(seconds) // 60


async def plan(
    user_id: int, *, harder: int, seed: int, now: datetime, changes: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, object]:
    """`harder`: steps of 0.3 stars from the level of the player. `seed`: another one gives other maps.
    `changes`: both of them for single tasks."""
    database = app.state.services.database
    data = await database.fetch_val("SELECT data FROM training_profiles WHERE user_id = :id", {"id": user_id})
    tasks = tasks_of(json.loads(data).get("tips", []) if data else [])
    day, since = training_day(now)
    ticked = {
        row["task"]
        for row in await database.fetch_all(
            "SELECT task FROM training_ticks WHERE user_id = :user_id AND day = :day",
            {"user_id": user_id, "day": day},
        )
    }
    # from the days before: the lists stay as they are while the player plays them
    level = (await player_level(user_id, before=since) if tasks else None) or USUAL_LEVEL
    for task in tasks:
        more, page = (changes or {}).get(task["key"], (harder, seed))
        stars = max(1.0, level + 0.3 * more)
        # harder streams are faster ones: by 5 BPM and only a bit by stars
        asked = dict(task)
        if task["key"] == "streams":
            stars = max(1.0, level + 0.1 * more)
            asked["bpm"] = task["bpm_maps"] = max(80, task["bpm"] + 5 * more)
        task["stars"] = shown_stars(task["key"], stars)
        # the same maps all day, until the player asks for others
        task["maps"] = await _maps(user_id, asked, stars, since=since, order=f"{user_id} {day} {task['key']}", page=page)
        task["amount"] = await _done(user_id, task, since)
        task["ticked"] = task["key"] in ticked
        task["done"] = task["ticked"] or task["amount"] >= task["goal"]
    return {"day": day, "stars": round(max(1.0, level + 0.3 * harder), 1), "tasks": tasks}


async def tick(user_id: int, task: str, *, done: bool, now: datetime) -> None:
    values = {"user_id": user_id, "day": training_day(now)[0], "task": task}
    await app.state.services.database.execute(
        "INSERT IGNORE INTO training_ticks (user_id, day, task) VALUES (:user_id, :day, :task)"
        if done
        else "DELETE FROM training_ticks WHERE user_id = :user_id AND day = :day AND task = :task",
        values,
    )
