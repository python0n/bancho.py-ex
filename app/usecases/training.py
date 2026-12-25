"""Plays from the computers of players for the training center on the website.

TSG Lazer reads the replays of osu!stable on the disk and sends only numbers, in the same
form in which Shiina keeps those it works out itself (sh_training_plays). Shiina reads both
tables, writes the finished profile to training_profiles, and the game asks for it there.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Sequence
from typing import Any
from typing import TypedDict

import app.state

# four groups of jumps and five of streams
GROUPS, NUMBERS = 9, 9
MAX_NOTES = 50_000
MAX_PLAYS = 100_000
FIRST_PLAY = 1_189_900_800  # osu! came out in September 2007

_NUMBER = re.compile(r"-?\d{1,12}(\.\d{1,3})?")


class ImportedPlay(TypedDict):
    replay: str
    map_md5: str
    played_at: int
    score: int
    max_combo: int
    misses: int
    data: str | None


def valid_measure(text: str) -> bool:
    """Whether the numbers could come from a play; they are shown only to the player."""
    groups = text.split(";")
    if len(groups) != GROUPS:
        return False
    for group in groups:
        if not group:
            continue
        parts = group.split(" ")
        if len(parts) != NUMBERS or not all(_NUMBER.fullmatch(p) for p in parts):
            return False
        notes, missed, hit, along, along2, side, side2, error2, bad = map(float, parts)
        if not 0 < notes <= MAX_NOTES or min(missed, hit, along2, side2, error2, bad) < 0:
            return False
        # a circle is hit at most one radius from its centre and 200 ms from its time
        if missed + hit != notes or bad > hit or abs(along) > hit * 1.01 or abs(side) > hit * 1.01:
            return False
        if along2 + side2 > hit * 1.02 or error2 > hit * 400**2:
            return False
    return True


def valid_play(play: ImportedPlay) -> bool:
    if not FIRST_PLAY <= play["played_at"] <= time.time() + 86400:
        return False
    return play["data"] is None or valid_measure(play["data"])


async def known(user_id: int) -> list[str]:
    """Beginnings of the hashes of all replays this player has sent."""
    rows = await app.state.services.database.fetch_all(
        "SELECT LEFT(replay, 16) AS replay FROM training_imports WHERE user_id = :user_id",
        {"user_id": user_id},
    )
    return [row["replay"] for row in rows]


async def save(user_id: int, plays: Sequence[ImportedPlay]) -> dict[str, int]:
    """Plays which are on the server too are kept without numbers, not to count them twice."""
    database = app.state.services.database
    amount = await database.fetch_val(
        "SELECT COUNT(*) FROM training_imports WHERE user_id = :user_id",
        {"user_id": user_id},
    )
    plays = plays[: max(0, MAX_PLAYS - amount)]
    if not plays:
        return {"saved": 0, "on_server": 0}

    maps = {f"map{i}": md5 for i, md5 in enumerate({p["map_md5"] for p in plays})}
    rows = await database.fetch_all(
        "SELECT map_md5, score, max_combo, nmiss FROM scores WHERE userid = :user_id AND status > 0 "
        f"AND mode = 0 AND map_md5 IN ({', '.join(':' + key for key in maps)})",
        {"user_id": user_id, **maps},
    )
    here = {(r["map_md5"], r["score"], r["max_combo"], r["nmiss"]) for r in rows}

    values: list[dict[str, Any]] = []
    on_server = 0
    for play in plays:
        data = play["data"]
        if (play["map_md5"], play["score"], play["max_combo"], play["misses"]) in here:
            on_server += 1
            data = None
        values.append(
            {
                "user_id": user_id,
                "replay": play["replay"],
                "played_at": play["played_at"],
                "data": data,
            },
        )
    await database.execute_many(
        "INSERT IGNORE INTO training_imports (user_id, replay, played_at, data) "
        "VALUES (:user_id, :replay, FROM_UNIXTIME(:played_at), :data)",
        values,
    )
    return {"saved": sum(v["data"] is not None for v in values), "on_server": on_server}


def valid_playcounts(plays: dict[str, int]) -> bool:
    """Months as 2026-12, from the first month of osu! to the current one."""
    this_month = time.strftime("%Y-%m", time.gmtime(time.time() + 86400))
    return all(
        re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month) and "2007-09" <= month <= this_month and 0 <= n <= 200_000
        for month, n in plays.items()
    )


async def save_playcounts(user_id: int, plays: dict[str, int]) -> None:
    """The playcount on the official server, typed in by the player; replaces the previous one."""
    database = app.state.services.database
    async with database.transaction():
        await database.execute(
            "DELETE FROM training_playcounts WHERE user_id = :user_id",
            {"user_id": user_id},
        )
        if plays:
            await database.execute_many(
                "INSERT INTO training_playcounts (user_id, month, plays) VALUES (:user_id, :month, :plays)",
                [{"user_id": user_id, "month": month, "plays": n} for month, n in plays.items()],
            )
    await ask(user_id)


async def clear(user_id: int) -> None:
    await app.state.services.database.execute(
        "DELETE FROM training_imports WHERE user_id = :user_id",
        {"user_id": user_id},
    )
    await ask(user_id)


async def ask(user_id: int) -> None:
    """Shiina looks for these every few seconds."""
    await app.state.services.database.execute(
        "INSERT INTO training_profiles (user_id, asked_at) VALUES (:user_id, NOW(3)) "
        "ON DUPLICATE KEY UPDATE asked_at = NOW(3)",
        {"user_id": user_id},
    )


async def profile(user_id: int) -> dict[str, object]:
    """`ready` is false as long as the website has not answered the last `ask`."""
    database = app.state.services.database
    row = await database.fetch_one(
        "SELECT data, made_at IS NOT NULL AND made_at >= asked_at AS ready "
        "FROM training_profiles WHERE user_id = :user_id",
        {"user_id": user_id},
    )
    imported = await database.fetch_val(
        "SELECT COUNT(data) FROM training_imports WHERE user_id = :user_id",
        {"user_id": user_id},
    )
    months = await database.fetch_all(
        "SELECT month, plays FROM training_playcounts WHERE user_id = :user_id ORDER BY month",
        {"user_id": user_id},
    )
    data = row["data"] if row is not None else None
    return {
        "ready": bool(row is not None and row["ready"]),
        "imported": imported,
        "playcounts": {row["month"]: row["plays"] for row in months},
        "profile": json.loads(data) if data else None,
    }
