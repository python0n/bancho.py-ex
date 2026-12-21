"""Accounts for the lazer gateway (tsg-lazer).

The gateway never sees password hashes and has no database access: it sends
what the player typed (md5, like the stable client) and gets back a few
fields. Not reachable from the internet: nginx adds X-Forwarded-For to
everything it passes on, and requests carrying it are refused here.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Literal

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import status
from fastapi.param_functions import Header
from fastapi.requests import Request
from pydantic import BaseModel
from pydantic import Field

import app.settings
import app.state
from app.repositories import users as users_repo
from app.usecases import passwords


def only_gateway(
    request: Request,
    x_lazer_key: str | None = Header(None, include_in_schema=False),
) -> None:
    key = app.settings.LAZER_API_KEY
    if (
        not key
        or x_lazer_key is None
        or "x-forwarded-for" in request.headers
        or not secrets.compare_digest(x_lazer_key.encode(), key.encode())
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)


router = APIRouter(
    prefix="/lazer",
    include_in_schema=False,
    dependencies=[Depends(only_gateway)],
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password_md5: str = Field(pattern=r"^[0-9a-f]{32}$")
    ip: str | None = Field(None, max_length=64)


class AccountRequest(BaseModel):
    id: int = Field(ge=1, le=2_147_483_647)


def _answer(user: users_repo.User) -> dict[str, object]:
    # changes with the password, so tokens given out before stop working
    digest = hashlib.sha256(b"lazer:" + user["pw_bcrypt"].encode()).digest()
    return {
        "account": {
            "id": user["id"],
            "name": user["name"],
            "priv": int(user["priv"]),
            "country": user["country"],
            "silence_end": user["silence_end"],
            "key_version": int.from_bytes(digest[:4], "big") >> 1,
        },
    }


@router.post("/login")
async def lazer_login(args: LoginRequest) -> dict[str, object]:
    user = await users_repo.fetch_one(name=args.username, fetch_all_fields=True)
    if (
        user is None
        or user["id"] == 1  # the bot
        or not await passwords.verify(
            user["pw_bcrypt"].encode(),
            args.password_md5.encode(),
            scope=passwords.SCOPE_LAZER,
            ip=args.ip,
            account_name=user["name"],
        )
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED)
    return _answer(user)


@router.post("/account")
async def lazer_account(args: AccountRequest) -> dict[str, object]:
    user = await users_repo.fetch_one(id=args.id, fetch_all_fields=True)
    if user is None or user["id"] == 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return _answer(user)


# --- reading scores -------------------------------------------------------
# Only SELECTs. Rows go out as they are, the gateway turns them into the
# format of the lazer api. Restricted players are left out everywhere.

SCORE_COLUMNS = (
    "s.id, s.userid, s.score, s.pp, s.acc, s.max_combo, s.mods, s.n300, s.n100, "
    "s.n50, s.nmiss, s.ngeki, s.nkatu, s.grade, s.status, s.mode, s.play_time, "
    "s.time_elapsed, s.perfect"
)
MAP_COLUMNS = (
    "b.id map_id, b.set_id, b.status map_status, b.md5, b.artist, b.title, b.version, "
    "b.creator, b.last_update, b.total_length, b.max_combo map_max_combo, b.plays, "
    "b.passes, b.mode map_mode, b.bpm, b.cs, b.ar, b.od, b.hp, b.diff"
)
# mods that do not split a "with these mods" leaderboard:
# TD, SD, RX, NC (always together with DT), AP, PF, V2
IGNORED_MODS = 4 | 32 | 128 | 512 | 8192 | 16384 | 1 << 29
MODES = (0, 1, 2, 3, 4, 5, 6, 8)


def _metric(mode: int) -> str:
    """What a map leaderboard is sorted by, the same as in the game."""
    return "pp" if mode >= 4 else "score"


def _best_statuses(mode: int) -> str:
    # 2 = best by pp, 3 = best by score when it is a different play
    return "(2)" if mode >= 4 else "(2, 3)"


def _check_mode(mode: int) -> None:
    if mode not in MODES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)


class MapScoresRequest(BaseModel):
    map_id: int = Field(ge=1, le=2_147_483_647)
    mode: int
    limit: int = Field(50, ge=1, le=100)
    user_id: int | None = None  # whose own position to add
    country: str | None = Field(None, pattern=r"^[a-z]{2}$")
    mods: int | None = Field(None, ge=0, le=2_147_483_647)


@router.post("/map_scores")
async def lazer_map_scores(args: MapScoresRequest) -> dict[str, object]:
    _check_mode(args.mode)
    metric = _metric(args.mode)
    params: dict[str, object] = {"map_id": args.map_id, "mode": args.mode}

    where = f"s.status IN {_best_statuses(args.mode)}"
    if args.mods is not None:
        # any passed play counts here, the best one may be with other mods
        where = "s.status IN (1, 2, 3) AND (s.mods & ~:ignored) = :mods"
        params |= {"ignored": IGNORED_MODS, "mods": args.mods & ~IGNORED_MODS}
    if args.country is not None:
        where += " AND u.country = :country"
        params["country"] = args.country

    rows = await app.state.services.database.fetch_all(
        f"SELECT * FROM (SELECT {SCORE_COLUMNS}, u.name, u.country, b.status map_status, "
        f"ROW_NUMBER() OVER (PARTITION BY s.userid ORDER BY s.{metric} DESC, s.id) rn "
        "FROM scores s "
        "INNER JOIN maps b ON b.md5 = s.map_md5 "
        "INNER JOIN users u ON u.id = s.userid "
        f"WHERE b.id = :map_id AND s.mode = :mode AND u.priv & 1 AND {where}) t "
        f"WHERE t.rn = 1 ORDER BY t.{metric} DESC, t.id",
        params,
    )
    scores = [dict(row) for row in rows]
    own = next(
        ((i, s) for i, s in enumerate(scores, start=1) if s["userid"] == args.user_id),
        None,
    )
    return {
        "count": len(scores),
        "scores": scores[: args.limit],
        "own": {"position": own[0], "score": own[1]} if own else None,
    }


class PlayerScoresRequest(BaseModel):
    user_id: int = Field(ge=1, le=2_147_483_647)
    mode: int
    scope: Literal["best", "firsts", "recent", "pinned"]
    limit: int = Field(50, ge=1, le=100)
    offset: int = Field(0, ge=0, le=100_000)


def _player_scores_query(scope: str, mode: int) -> tuple[str, str]:
    """FROM ... WHERE ... and ORDER BY of one section of a profile."""
    base = (
        "FROM scores s INNER JOIN maps b ON b.md5 = s.map_md5 "
        "INNER JOIN users u ON u.id = s.userid "
        "WHERE s.userid = :user_id AND s.mode = :mode AND u.priv & 1 "
    )
    if scope == "best":
        return base + "AND s.status = 2 AND b.status IN (2, 3) ", "s.pp DESC, s.id"
    if scope == "recent":
        return base + "AND s.status != 0 ", "s.id DESC"
    if scope == "pinned":
        return base + "AND s.pinned = 1 ", "s.pin_order, s.id"

    metric, statuses = _metric(mode), _best_statuses(mode)
    first = (
        "AND s.id IN (SELECT id FROM (SELECT o.id, "
        f"ROW_NUMBER() OVER (PARTITION BY o.map_md5 ORDER BY o.{metric} DESC, o.id) rn "
        "FROM scores o INNER JOIN users ou ON ou.id = o.userid "
        f"WHERE o.mode = :mode AND o.status IN {statuses} AND ou.priv & 1) r WHERE r.rn = 1) "
    )
    return (
        base + f"AND s.status IN {statuses} AND b.status IN (2, 3, 4, 5) " + first,
        "s.id DESC",
    )


@router.post("/player_scores")
async def lazer_player_scores(args: PlayerScoresRequest) -> dict[str, object]:
    _check_mode(args.mode)
    source, order = _player_scores_query(args.scope, args.mode)
    rows = await app.state.services.database.fetch_all(
        f"SELECT {SCORE_COLUMNS}, {MAP_COLUMNS} {source}"
        f"ORDER BY {order} LIMIT :limit OFFSET :offset",
        args.model_dump(include={"user_id", "mode", "limit", "offset"}),
    )
    return {"scores": [dict(row) for row in rows]}


class ProfileRequest(BaseModel):
    user_id: int = Field(ge=1, le=2_147_483_647)
    mode: int


@router.post("/profile_counts")
async def lazer_profile_counts(args: ProfileRequest) -> dict[str, object]:
    """Numbers shown next to the sections of a profile, and plays per month."""
    _check_mode(args.mode)
    db = app.state.services.database
    params = {"user_id": args.user_id, "mode": args.mode}

    counts: dict[str, int] = {}
    for scope in ("best", "firsts", "recent", "pinned"):
        source, _ = _player_scores_query(scope, args.mode)
        counts[scope] = await db.fetch_val(f"SELECT COUNT(*) {source}", params)
    counts["most_played"] = await db.fetch_val(
        "SELECT COUNT(DISTINCT s.map_md5) FROM scores s "
        "INNER JOIN maps b ON b.md5 = s.map_md5 "
        "WHERE s.userid = :user_id AND s.mode = :mode",
        params,
    )
    months = await db.fetch_all(
        "SELECT DATE_FORMAT(play_time, '%Y-%m-01') month, COUNT(*) plays FROM scores "
        "WHERE userid = :user_id AND mode = :mode GROUP BY month ORDER BY month",
        params,
    )
    return {"counts": counts, "months": [dict(row) for row in months]}
