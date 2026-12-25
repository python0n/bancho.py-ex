"""History of multiplayer rooms of lazer, in the same tables as matches from stable.

The rooms themselves live in the gateway; it reports here what happens in them.
"""

from __future__ import annotations

from typing import Any

import app.state.services

NO_SLOT = 255  # these matches are not on the list of bancho
EVENTS = {"join", "leave", "host_change"}


async def _run(query: str, **values: Any) -> int:
    return await app.state.services.database.execute(query, values)


async def open_match(user_id: int, name: str) -> int:
    return await _run(
        "INSERT INTO mp_matches (bancho_slot, name, creator_id, created_at, lazer) "
        "VALUES (:slot, :name, :creator, NOW(), 1)",
        slot=NO_SLOT, name=name[:128], creator=user_id,
    )


async def rename(match_id: int, name: str) -> None:
    await _run(
        "UPDATE mp_matches SET name = :name WHERE id = :id AND lazer = 1", id=match_id, name=name[:128],
    )


async def add_event(match_id: int, kind: str, user_id: int) -> None:
    if kind in EVENTS:
        await _run(
            "INSERT INTO mp_match_events (match_id, type, user_id) VALUES (:id, :kind, :user)",
            id=match_id, kind=kind, user=user_id,
        )


async def begin_game(
    match_id: int, map_id: int, md5: str, mode: int, mods: int, team_type: int,
) -> int:
    return await _run(
        "INSERT INTO mp_match_games (match_id, map_id, map_md5, mode, scoring_type, team_type, mods, started_at) "
        "VALUES (:id, :map, :md5, :mode, 0, :teams, :mods, NOW())",
        id=match_id, map=map_id, md5=md5, mode=mode, teams=team_type, mods=mods,
    )


async def end_game(game_id: int, scores: list[dict[str, int]]) -> None:
    """`scores`: user_id, score_id and team (0 none, 1 blue, 2 red, as in stable)."""
    for score in scores:
        await _run(
            "INSERT INTO mp_match_scores (game_id, user_id, score, acc, max_combo, mods, n300, n100, "
            "n50, nmiss, ngeki, nkatu, grade, passed, team, score_id) "
            "SELECT :game, s.userid, s.score, s.acc, s.max_combo, s.mods, s.n300, s.n100, s.n50, "
            "s.nmiss, s.ngeki, s.nkatu, s.grade, s.status != 0, :team, s.id "
            "FROM scores s WHERE s.id = :score AND s.userid = :user",
            game=game_id, team=score["team"], score=score["score_id"], user=score["user_id"],
        )
    await _run("UPDATE mp_match_games SET ended_at = NOW() WHERE id = :id", id=game_id)


async def close(match_id: int | None) -> None:
    """None: all of them, the gateway has just started and there are no rooms yet."""
    if match_id is None:
        await _run(
            "UPDATE mp_match_games g INNER JOIN mp_matches m ON m.id = g.match_id "
            "SET g.ended_at = NOW() WHERE m.lazer = 1 AND g.ended_at IS NULL",
        )
        await _run("UPDATE mp_matches SET ended_at = NOW() WHERE lazer = 1 AND ended_at IS NULL")
    else:
        await _run(
            "UPDATE mp_matches SET ended_at = NOW() WHERE id = :id AND lazer = 1 AND ended_at IS NULL",
            id=match_id,
        )
