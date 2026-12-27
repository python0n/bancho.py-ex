"""Duels of TSG!tilt: the level of the players, maps for them and what is left after a duel.

The rules and the duels in progress live in the gateway of lazer.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from typing import TypedDict

import app.state
from app.usecases import seasons
from app.usecases import training_plan

NEW_PLAYER = 2.5
# Nerves are the points of this mode: what a win gives, against a player and against each level of tsgsama.
WIN_NERVES = 30
PROGRAM_NERVES = (10, 20, 30, 40)
TOTAL_NERVES = 10
LOST_NERVES = -10
LEFT_NERVES = -20
# two friends cannot play each other to the top: so many duels of a pair count in 24 hours
COUNTED_A_DAY = 3
GHOSTS = ("fullcombo", "retry", "afk", "farm", "energy", "sniper", "choke", "teacher", "sleep")


class PlayedMap(TypedDict):
    user_id: int
    hit_user_id: int
    map_id: int
    score_id: int | None
    round: int
    power: int
    mods: str
    misses: int
    missed: float
    passed: bool
    gained: int
    accuracy: float | None
    max_combo: int | None


async def _story(user_id: int) -> dict[str, Any]:
    row = await app.state.services.database.fetch_one(
        "SELECT wins, losses, ghosts, offered FROM duel_story WHERE user_id = :user_id", {"user_id": user_id},
    )
    if row is None:
        return {"wins": 0, "losses": 0, "ghosts": {}, "offered": []}
    return {
        "wins": row["wins"],
        "losses": row["losses"],
        "ghosts": json.loads(row["ghosts"]),
        "offered": json.loads(row["offered"]),
    }


async def player(user_id: int) -> dict[str, Any]:
    """Stars the player handles, their nerves and how far they got with tsgsama."""
    nerves = await app.state.services.database.fetch_val(
        "SELECT nerves FROM duel_nerves WHERE user_id = :user_id", {"user_id": user_id},
    )
    season = await seasons.current(seasons.TILT)
    return {
        "season": season and {"number": season["number"], "ends_at": season["ends_at"].isoformat() + "Z"},
        "level": round(await training_plan.player_level(user_id) or NEW_PLAYER, 2),
        "nerves": nerves or 0,
        "story": await _story(user_id),
    }


async def find_map(
    stars: float, length: tuple[int, int], without_sets: Sequence[int], only_maps: Sequence[int] = (),
) -> dict[str, Any] | None:
    """A ranked map of about that many stars and between so many seconds. `only_maps`: those the program can play."""
    skipped = ",".join(str(int(set_id)) for set_id in without_sets) or "0"
    known = f"AND m.id IN ({','.join(str(int(map_id)) for map_id in only_maps)}) " if only_maps else ""
    for wider in (0.1, 0.25, 0.6, 1.5, 20.0):
        row = await app.state.services.database.fetch_one(
            f"SELECT {training_plan.FIELDS}, m.od, m.md5, m.max_combo FROM maps m WHERE m.mode = 0 AND m.status IN (2, 3, 5) "
            "AND m.total_length BETWEEN :shortest AND :longest AND m.diff BETWEEN :low AND :high "
            f"{known}AND m.set_id NOT IN ({skipped}) ORDER BY RAND() LIMIT 1",
            {"shortest": length[0], "longest": length[1], "low": stars - wider, "high": stars + wider},
        )
        if row is not None:
            return dict(row)
    return None


def nerves_for(*, won: bool, total: bool, left: bool, story_level: int | None) -> int:
    """What a duel changes for one of the players."""
    if not won:
        return LEFT_NERVES if left else LOST_NERVES
    gained = WIN_NERVES if story_level is None else PROGRAM_NERVES[min(story_level, len(PROGRAM_NERVES) - 1)]
    return gained + (TOTAL_NERVES if total else 0)


async def _count_nerves(
    challenger_id: int, boss_id: int, winner_id: int, *, total: bool, left: bool, story_level: int | None,
) -> dict[int, int]:
    """Nerves of both after the duel. tsgsama has none, she plays on a different level with everybody."""
    database = app.state.services.database
    players = [challenger_id] if story_level is not None else [challenger_id, boss_id]
    counts = True
    if story_level is None:
        today = await database.fetch_val(
            "SELECT COUNT(*) FROM duels WHERE ended_at > UTC_TIMESTAMP() - INTERVAL 1 DAY AND story_level IS NULL "
            "AND ((challenger_id = :one AND boss_id = :two) OR (challenger_id = :two AND boss_id = :one))",
            {"one": challenger_id, "two": boss_id},
        )
        counts = today < COUNTED_A_DAY
    after = {}
    for user_id in sorted(players):
        change = nerves_for(won=winner_id == user_id, total=total, left=left, story_level=story_level) if counts else 0
        await database.execute(
            "INSERT INTO duel_nerves (user_id, nerves) VALUES (:user_id, GREATEST(0, :change)) "
            "ON DUPLICATE KEY UPDATE nerves = GREATEST(0, nerves + :change)",
            {"user_id": user_id, "change": change},
        )
        after[user_id] = await database.fetch_val(
            "SELECT nerves FROM duel_nerves WHERE user_id = :user_id", {"user_id": user_id},
        )
    return after


async def save(
    *,
    challenger_id: int,
    boss_id: int,
    winner_id: int,
    reason: str,
    total: bool,
    rounds: int,
    story_level: int | None,
    offered: Sequence[str],
    started_at: datetime,
    ended_at: datetime,
    log: Sequence[dict[str, Any]],
    maps: Sequence[PlayedMap],
) -> int:
    """Keeps the duel and, against tsgsama, the progress of the player. Returns its id."""
    database = app.state.services.database
    async with database.transaction():
        nerves = await _count_nerves(
            challenger_id, boss_id, winner_id, total=total, left=reason == "left", story_level=story_level,
        )
        duel_id = await database.execute(
            "INSERT INTO duels (challenger_id, boss_id, winner_id, reason, total, rounds, story_level, "
            "started_at, ended_at, log, challenger_nerves, boss_nerves) VALUES (:challenger_id, :boss_id, :winner_id, :reason, :total, :rounds, "
            ":story_level, :started_at, :ended_at, :log, :challenger_nerves, :boss_nerves)",
            {
                "challenger_id": challenger_id,
                "boss_id": boss_id,
                "winner_id": winner_id,
                "reason": reason,
                "total": total,
                "rounds": rounds,
                "story_level": story_level,
                "started_at": started_at.replace(tzinfo=None),
                "ended_at": ended_at.replace(tzinfo=None),
                "log": json.dumps(log, separators=(",", ":")),
                "challenger_nerves": nerves.get(challenger_id),
                "boss_nerves": nerves.get(boss_id),
            },
        )
        if maps:
            await database.execute_many(
                "INSERT INTO duel_maps (duel_id, number, user_id, hit_user_id, map_id, score_id, round, power, mods, "
                "misses, missed, passed, gained, accuracy, max_combo) VALUES (:duel_id, :number, :user_id, :hit_user_id, :map_id, "
                ":score_id, :round, :power, :mods, :misses, :missed, :passed, :gained, :accuracy, :max_combo)",
                [{"duel_id": duel_id, "number": number, **played} for number, played in enumerate(maps, 1)],
            )
        if story_level is not None:
            won = winner_id == challenger_id
            await database.execute(
                "INSERT INTO duel_story (user_id, wins, losses, ghosts, offered) VALUES (:user_id, :won, :lost, '{}', "
                ":offered) ON DUPLICATE KEY UPDATE wins = wins + VALUES(wins), losses = losses + VALUES(losses), "
                "offered = IF(VALUES(wins), VALUES(offered), offered)",
                {"user_id": challenger_id, "won": won, "lost": not won, "offered": json.dumps(list(offered))},
            )
    return int(duel_id)


def with_ghost(story: dict[str, Any], ghost: str) -> dict[str, int] | None:
    """Ghosts of the player after taking this one, None when it was not offered."""
    if ghost not in story["offered"]:
        return None
    ghosts: dict[str, int] = story["ghosts"]
    return ghosts | {ghost: ghosts.get(ghost, 0) + 1}


async def take_ghost(user_id: int, ghost: str) -> dict[str, Any] | None:
    story = await _story(user_id)
    ghosts = with_ghost(story, ghost)
    if ghosts is None:
        return None
    # only as long as nobody took one in the meantime
    await app.state.services.database.execute(
        "UPDATE duel_story SET ghosts = :ghosts, offered = '[]' WHERE user_id = :user_id AND offered <> '[]'",
        {"user_id": user_id, "ghosts": json.dumps(ghosts)},
    )
    return await _story(user_id)
