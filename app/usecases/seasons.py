"""Seasons of TSG!cheat and TSG!tilt: every few months the rankings start again and the old ones go to the history.

Rows of `seasons` are in UTC. The one without `closed_at` is on now; once its time is up, it is closed and
the next one begins. Season 0 is everything from before there were any.
"""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import app.packets
import app.state
from app.logging import Ansi
from app.logging import log

CHEAT, TILT = "cheat", "tilt"
KINDS = (CHEAT, TILT)
NAMES = {CHEAT: "TSG!cheat", TILT: "TSG!tilt"}
FIRST_CHEAT_MODE = 12

# They begin with a quarter, so that everybody knows when. The first one of all may take a bit longer.
MONTHS = (1, 4, 7, 10)
SHORTEST_DAYS = 45
ZONE = ZoneInfo("Europe/Warsaw")

COUNTED = "tscore, rscore, pp, plays, playtime, acc, max_combo, total_hits, xh_count, x_count, sh_count, s_count, a_count"


def end_of(start: datetime) -> datetime:
    """When a season which begins now is over: the first quarter that is far enough. Both in UTC, without a zone."""
    local = start.replace(tzinfo=UTC).astimezone(ZONE)
    for year in (local.year, local.year + 1):
        for month in MONTHS:
            end = datetime(year, month, 1, tzinfo=ZONE)
            if (end - local).days >= SHORTEST_DAYS:
                return end.astimezone(UTC).replace(tzinfo=None)
    raise AssertionError("there is always a next quarter")


async def current(kind: str) -> dict[str, Any] | None:
    row = await app.state.services.database.fetch_one(
        "SELECT number, starts_at, ends_at FROM seasons WHERE kind = :kind AND closed_at IS NULL ORDER BY number DESC LIMIT 1",
        {"kind": kind},
    )
    return dict(row) if row is not None else None


async def every(kind: str) -> list[dict[str, Any]]:
    """All of them, the newest first."""
    rows = await app.state.services.database.fetch_all(
        "SELECT number, starts_at, ends_at, closed_at IS NULL now FROM seasons WHERE kind = :kind ORDER BY number DESC",
        {"kind": kind},
    )
    return [
        {
            "number": row["number"], "now": bool(row["now"]),
            "starts_at": row["starts_at"].isoformat() + "Z", "ends_at": row["ends_at"].isoformat() + "Z",
        }
        for row in rows
    ]


async def cheat_ranking(number: int, mode: int, limit: int, offset: int) -> list[dict[str, Any]]:
    """A season which is over, with the columns of an ordinary leaderboard."""
    rows = await app.state.services.database.fetch_all(
        f"SELECT u.id player_id, u.name, u.country, {', '.join(f's.{name}' for name in COUNTED.split(', '))}, "
        "c.id clan_id, c.name clan_name, c.tag clan_tag FROM season_cheat s JOIN users u ON u.id = s.user_id "
        "LEFT JOIN clans c ON c.id = u.clan_id WHERE s.season = :season AND s.mode = :mode AND s.place > 0 AND u.priv & 1 "
        "ORDER BY s.place, u.id LIMIT :limit OFFSET :offset",
        {"season": number, "mode": mode, "limit": limit, "offset": offset},
    )
    return [dict(row) for row in rows]


async def tilt_ranking(season: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """The season which is on or one of the past ones, by nerves."""
    source = (
        "(SELECT user_id, nerves FROM duel_nerves)" if season["now"]
        else f"(SELECT user_id, nerves FROM season_tilt WHERE season = {int(season['number'])} AND place > 0)"
    )
    duels = (
        "(SELECT COUNT(*) FROM duels d WHERE (d.challenger_id = u.id OR d.boss_id = u.id) "
        "AND d.ended_at >= :starts AND d.ended_at < :ends AND d.winner_id"
    )
    rows = await app.state.services.database.fetch_all(
        f"SELECT u.id, u.name, u.country, n.nerves, {duels} = u.id) won, {duels} <> u.id) lost "
        f"FROM {source} n JOIN users u ON u.id = n.user_id WHERE u.priv & 1 ORDER BY n.nerves DESC, u.id LIMIT :limit",
        {
            "limit": limit,
            **{name: datetime.fromisoformat(season[f"{name}_at"]).replace(tzinfo=None) for name in ("starts", "ends")},
        },
    )
    return [dict(row) for row in rows]


async def _archive_cheat(number: int) -> None:
    db = app.state.services.database
    season = {"season": number, "mode": FIRST_CHEAT_MODE}
    await db.execute(
        f"INSERT INTO season_cheat (season, user_id, mode, place, {COUNTED}) "
        "SELECT :season, s.id, s.mode, IF(u.priv & 1 AND s.pp > 0, "
        "RANK() OVER (PARTITION BY s.mode, (u.priv & 1 AND s.pp > 0) ORDER BY s.pp DESC), 0), "
        f"{', '.join(f's.{name}' for name in COUNTED.split(', '))} "
        "FROM stats s JOIN users u ON u.id = s.id WHERE s.mode >= :mode AND s.plays > 0",
        season,
    )
    # what was the best of the season; the rest of the server takes only statuses 1 to 3 for rankings
    await db.execute(
        "INSERT INTO season_scores (score_id, season, status) "
        "SELECT id, :season, status FROM scores WHERE mode >= :mode AND status IN (1, 2, 3)",
        season,
    )
    await db.execute(
        "UPDATE scores SET status = 5 WHERE mode >= :mode AND status IN (1, 2, 3)", {"mode": FIRST_CHEAT_MODE},
    )
    await db.execute(
        f"UPDATE stats SET {', '.join(f'{name} = 0' for name in COUNTED.split(', '))} WHERE mode >= :mode",
        {"mode": FIRST_CHEAT_MODE},
    )


async def _archive_tilt(number: int) -> None:
    db = app.state.services.database
    await db.execute(
        "INSERT INTO season_tilt (season, user_id, nerves, place, wins, losses, ghosts) "
        "SELECT :season, p.user_id, COALESCE(n.nerves, 0), IF(u.priv & 1 AND n.nerves IS NOT NULL, "
        "RANK() OVER (PARTITION BY (u.priv & 1 AND n.nerves IS NOT NULL) ORDER BY n.nerves DESC), 0), "
        "COALESCE(s.wins, 0), COALESCE(s.losses, 0), COALESCE(s.ghosts, '{}') "
        "FROM (SELECT user_id FROM duel_nerves UNION SELECT user_id FROM duel_story) p "
        "JOIN users u ON u.id = p.user_id LEFT JOIN duel_nerves n ON n.user_id = p.user_id "
        "LEFT JOIN duel_story s ON s.user_id = p.user_id",
        {"season": number},
    )
    await db.execute("DELETE FROM duel_nerves")
    await db.execute("DELETE FROM duel_story")


async def _forget_cheat_ranks() -> None:
    """Copies of what is in the database now."""
    redis = app.state.services.redis
    async for key in redis.scan_iter(match="bancho:leaderboard:*"):
        name = key.decode() if isinstance(key, bytes) else key
        mode = name.split(":")[2]
        if mode.isdecimal() and int(mode) >= FIRST_CHEAT_MODE:
            await redis.delete(key)
    for player in list(app.state.sessions.players):
        if not player.is_bot_client:
            await player.stats_from_sql_full()
    try:
        await app.state.services.database.execute(
            "DELETE FROM sh_rank_cache WHERE mode >= :mode", {"mode": FIRST_CHEAT_MODE},
        )
    except Exception as e:  # graphs of ranks belong to the website
        log(f"Graphs of cheat ranks were not cleared: {e!r}", Ansi.LYELLOW)


async def close(kind: str, now: datetime) -> int | None:
    """Ends the season which is on and begins the next one, whose number is returned. None: it is not over yet."""
    db = app.state.services.database
    async with db.transaction():
        season = await db.fetch_one(
            "SELECT number, ends_at FROM seasons WHERE kind = :kind AND closed_at IS NULL ORDER BY number DESC LIMIT 1 FOR UPDATE",
            {"kind": kind},
        )
        if season is None or season["ends_at"] > now:
            return None
        number = int(season["number"])
        await (_archive_cheat if kind == CHEAT else _archive_tilt)(number)
        await db.execute(
            "UPDATE seasons SET ends_at = :now, closed_at = :now WHERE kind = :kind AND number = :number",
            {"now": now, "kind": kind, "number": number},
        )
        await db.execute(
            "INSERT INTO seasons (kind, number, starts_at, ends_at) VALUES (:kind, :number, :now, :ends_at)",
            {"kind": kind, "number": number + 1, "now": now, "ends_at": end_of(now)},
        )
    if kind == CHEAT:
        await _forget_cheat_ranks()
    log(f"{NAMES[kind]}: season {number} is over, season {number + 1} begins.", Ansi.LGREEN)
    return number + 1


async def close_finished() -> None:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    for kind in KINDS:
        number = await close(kind, now)
        if number is not None:
            app.state.sessions.players.enqueue(
                app.packets.notification(f"Season {number} of {NAMES[kind]} has begun, everybody starts from zero."),
            )
