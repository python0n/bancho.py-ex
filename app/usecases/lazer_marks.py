"""Which scores come from the TSG lazer client, for the Discord bot.

The mods column only knows the mods of stable. What was really played (own
speeds, mods of lazer, cheats) is in lazer_scores, next to the score.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

import app.state.services


def lazer_mark(data: dict[str, Any]) -> dict[str, Any]:
    """The part of a play from lazer that is worth showing next to a score."""
    mark: dict[str, Any] = {"mods": data.get("mods") or []}
    if data.get("speed"):
        mark["speed"] = float(data["speed"])
    return mark


async def fetch_lazer_marks(score_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """score id -> {"mods": [...], "speed": 1.25}; scores from stable are left out."""
    ids = sorted({int(i) for i in score_ids})
    if not ids:
        return {}
    params = {f"id{n}": i for n, i in enumerate(ids)}
    rows = await app.state.services.database.fetch_all(
        "SELECT score_id, data FROM lazer_scores "
        f"WHERE score_id IN ({', '.join(f':{name}' for name in params)})",
        params,
    )
    marks: dict[int, dict[str, Any]] = {}
    for row in rows:
        try:
            data = json.loads(row["data"]) if isinstance(row["data"], (str, bytes)) else row["data"]
        except ValueError:
            data = None
        marks[row["score_id"]] = lazer_mark(data or {})
    return marks
