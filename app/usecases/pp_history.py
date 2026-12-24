"""How the pp of a player grew, day by day.

Nothing writes the pp down as it changes, but every score stays in the database, so the
total of any day can be counted again: the best play on each map until then, weighted like
in the stats. The scores have the pp of today's formula, so a rework moves the whole line
and never looks like somebody lost or gained pp on that day.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from datetime import timedelta
from typing import Any

import app.state.services

DAYS = 365


def _total(best: Iterable[float]) -> int:
    values = sorted(best, reverse=True)
    return round(
        sum(pp * 0.95**i for i, pp in enumerate(values)) + 416.6667 * (1 - 0.9994 ** len(values)),
    )


def history(rows: Iterable[tuple[date, str, float]], today: date) -> tuple[date | None, list[int]]:
    """The first day and the pp at the end of it and of every day after, today included.

    rows: day, map and pp of each play, oldest first.
    """
    best: dict[str, float] = {}
    totals: dict[date, int] = {}
    changed: date | None = None
    for day, map_md5, pp in rows:
        if pp <= best.get(map_md5, 0.0):
            continue
        if changed is not None and day != changed:
            totals[changed] = _total(best.values())
        best[map_md5] = pp
        changed = day
    if changed is None:
        return None, []
    totals[changed] = _total(best.values())

    start = max(min(totals), today - timedelta(days=DAYS - 1))
    # what was reached before the first day shown
    value = max(((day, total) for day, total in totals.items() if day <= start), default=(start, 0))[1]
    values = []
    for n in range((today - start).days + 1):
        value = totals.get(start + timedelta(days=n), value)
        values.append(value)
    return start, values


async def fetch(user_id: int, mode: int) -> dict[str, Any]:
    """{"start": "2026-01-31", "pp": [...]}, empty for somebody without pp."""
    rows = await app.state.services.database.fetch_all(
        # a replay from before the server counts from the day of the account
        "SELECT DATE(GREATEST(s.play_time, FROM_UNIXTIME(u.creation_time))) day, s.map_md5, s.pp "
        "FROM scores s INNER JOIN maps m ON m.md5 = s.map_md5 INNER JOIN users u ON u.id = s.userid "
        "WHERE s.userid = :user_id AND s.mode = :mode AND s.status IN (1, 2, 3) "
        "AND m.status IN (2, 3) AND s.pp > 0 ORDER BY day, s.id",
        {"user_id": user_id, "mode": mode},
    )
    today = await app.state.services.database.fetch_val("SELECT CURDATE()")
    start, values = history(((row["day"], row["map_md5"], float(row["pp"])) for row in rows), today)
    return {"start": start.isoformat() if start else None, "pp": values}
