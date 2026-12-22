"""Accounts, scores and maps for the lazer gateway (tsg-lazer).

The gateway never sees password hashes and has no database access: it sends
what the player typed (md5, like the stable client) and gets back a few
fields. Not reachable from the internet: nginx adds X-Forwarded-For to
everything it passes on, and requests carrying it are refused here.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from typing import Literal

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import status
from fastapi.param_functions import Header
from fastapi.requests import Request
from fastapi.responses import Response
from pydantic import BaseModel
from pydantic import Field

import app.settings
import app.state
from app.api.v1.api import api_get_replay
from app.logging import Ansi
from app.logging import log
from app.objects.beatmap import Beatmap
from app.objects.beatmap import ensure_osu_file_is_available
from app.objects.score import Score
from app.repositories import users as users_repo
from app.usecases import passwords
from app.usecases.replay_approval import REPLAYS_PATH
from app.usecases.replay_approval import ApprovalError
from app.usecases.replay_approval import save_replay_score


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
    "s.time_elapsed, s.perfect, "
    # the mods as picked in lazer, null for a score from stable
    "(SELECT JSON_EXTRACT(l.data, '$.mods') FROM lazer_scores l WHERE l.score_id = s.id) "
    "lazer_mods"
)
MAP_COLUMNS = (
    "b.id map_id, b.set_id, b.status map_status, b.md5, b.artist, b.title, b.version, "
    "b.creator, b.last_update, b.total_length, b.max_combo map_max_combo, b.plays, "
    "b.passes, b.mode map_mode, b.bpm, b.cs, b.ar, b.od, b.hp, b.diff"
)
# mods that do not split a "with these mods" leaderboard:
# TD, SD, RX, NC (always together with DT), AP, PF, V2
IGNORED_MODS = 4 | 32 | 128 | 512 | 8192 | 16384 | 1 << 29
MODES = (0, 1, 2, 3, 4, 5, 6, 8, 12, 16)


def _metric(mode: int) -> str:
    """What a map leaderboard is sorted by, the same as in the game."""
    return "pp" if mode >= 4 else "score"


def _best_statuses(mode: int) -> str:
    # 2 = best by pp, 3 = best by score when it is a different play
    return "(2)" if mode >= 4 else "(2, 3)"


def _with_replay(row: Any) -> dict[str, Any]:
    """The row of a score, saying if its replay can be watched."""
    return dict(row) | {"has_replay": (REPLAYS_PATH / f"{row['id']}.osr").is_file()}


def _check_mode(mode: int) -> None:
    if mode not in MODES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)


class MapScoresRequest(BaseModel):
    map_id: int = Field(ge=1, le=2_147_483_647)
    mode: int
    limit: int = Field(50, ge=1, le=100)
    user_id: int | None = None  # whose own position to add
    country: str | None = Field(None, pattern=r"^[a-z]{2}$")
    friends: bool = False  # only user_id and their friends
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
    if args.friends:
        where += (
            " AND (s.userid = :viewer OR s.userid IN (SELECT user2 FROM relationships "
            "WHERE user1 = :viewer AND type = 'friend'))"
        )
        params["viewer"] = args.user_id

    rows = await app.state.services.database.fetch_all(
        f"SELECT * FROM (SELECT {SCORE_COLUMNS}, u.name, u.country, b.status map_status, "
        "c.id clan_id, c.name clan_name, c.tag clan_tag, "
        f"ROW_NUMBER() OVER (PARTITION BY s.userid ORDER BY s.{metric} DESC, s.id) rn "
        "FROM scores s "
        "INNER JOIN maps b ON b.md5 = s.map_md5 "
        "INNER JOIN users u ON u.id = s.userid "
        "LEFT JOIN clans c ON c.id = u.clan_id "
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
        "scores": [_with_replay(score) for score in scores[: args.limit]],
        "own": {"position": own[0], "score": _with_replay(own[1])} if own else None,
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
    return {"scores": [_with_replay(row) for row in rows]}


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
    followers = await db.fetch_val(
        "SELECT COUNT(*) FROM relationships r INNER JOIN users u ON u.id = r.user1 "
        "WHERE r.user2 = :user_id AND r.type = 'friend' AND u.priv & 1",
        {"user_id": args.user_id},
    )
    return {
        "counts": counts,
        "months": [dict(row) for row in months],
        "followers": followers,
        "ranks": await _rank_history(args.user_id, args.mode),
        **await _site_profile(args.user_id),
    }


async def _website_rows(query: str, params: dict[str, object]) -> list[dict[str, Any]]:
    """Rows of a table that belongs to the website, nothing when it is not there."""
    try:
        return [dict(row) for row in await app.state.services.database.fetch_all(query, params)]
    except Exception as e:
        log(f"[lazer] no data of the website: {e!r}", Ansi.LYELLOW)
        return []


async def _site_profile(user_id: int) -> dict[str, object]:
    """What the profile on the website shows apart from scores."""
    db = app.state.services.database
    params: dict[str, object] = {"user_id": user_id}
    medals = await db.fetch_all(
        "SELECT a.id, a.file, a.name, a.`desc` FROM user_achievements ua "
        "INNER JOIN achievements a ON a.id = ua.achid WHERE ua.userid = :user_id ORDER BY a.id",
        params,
    )
    sets = await db.fetch_all(
        "SELECT o.set_id, b.status FROM bss_sets o INNER JOIN maps b ON b.set_id = o.set_id "
        "WHERE o.owner_id = :user_id",
        params,
    )
    discord = await _website_rows(
        "SELECT discord FROM sh_user_socials WHERE user_id = :user_id", params,
    )
    return {
        "medals": [dict(row) for row in medals],
        "maps": [dict(row) for row in sets],
        "badges": await _website_rows(
            "SELECT image, caption, awarded_date, link FROM user_badges "
            "WHERE userid = :user_id ORDER BY sort_order, id",
            params,
        ),
        "discord": discord[0]["discord"] if discord else None,
        "title": await db.fetch_val(
            "SELECT custom_badge_name FROM users WHERE id = :user_id", params,
        ),
        "favourites": await db.fetch_val(
            "SELECT COUNT(*) FROM favourites WHERE userid = :user_id", params,
        ),
        "comments": await db.fetch_val(
            "SELECT COUNT(*) FROM comments WHERE userid = :user_id", params,
        ),
        "online": app.state.sessions.players.get(id=user_id) is not None,
    }


RANK_DAYS = 90  # what the graph in the client shows, today included


async def _rank_history(user_id: int, mode: int) -> list[int]:
    """The rank on each of the last days, oldest first, 0 where it is not known."""
    try:
        rows = await app.state.services.database.fetch_all(
            "SELECT DATEDIFF(CURDATE(), date) ago, `rank` FROM sh_rank_cache "
            "WHERE user_id = :user_id AND mode = :mode "
            "AND date > CURDATE() - INTERVAL :days DAY AND date <= CURDATE()",
            {"user_id": user_id, "mode": mode, "days": RANK_DAYS},
        )
    except Exception as e:
        # the table belongs to the website, a server without it has no history
        log(f"[lazer] no rank history: {e!r}", Ansi.LYELLOW)
        return []
    ranks = [0] * RANK_DAYS
    for row in rows:
        ranks[-1 - row["ago"]] = row["rank"]
    return ranks


# --- replays --------------------------------------------------------------


class ReplayRequest(BaseModel):
    score_id: int = Field(ge=1, le=9_223_372_036_854_775_807)
    user_id: int = Field(ge=1, le=2_147_483_647)  # who watches


@router.post("/replay")
async def lazer_replay(args: ReplayRequest) -> Response:
    """An .osr file to watch in lazer; counts as a view, like in the game."""
    score = await Score.from_sql(args.score_id)
    if score is None or score.player is None or score.player.restricted:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    response = await api_get_replay(args.score_id, include_headers=True, internal=True)
    if response.status_code == status.HTTP_200_OK and args.user_id != score.player.id:
        await score.increment_replay_views()
    return response


# --- friends --------------------------------------------------------------


class FriendsRequest(BaseModel):
    user_id: int = Field(ge=1, le=2_147_483_647)


@router.post("/friends")
async def lazer_friends(args: FriendsRequest) -> dict[str, object]:
    rows = await app.state.services.database.fetch_all(
        "SELECT r.user2 id, EXISTS(SELECT 1 FROM relationships b WHERE b.user1 = r.user2 "
        "AND b.user2 = r.user1 AND b.type = 'friend') mutual "
        "FROM relationships r INNER JOIN users u ON u.id = r.user2 "
        "WHERE r.user1 = :user_id AND r.type = 'friend' AND r.user2 != 1 AND u.priv & 1",
        {"user_id": args.user_id},
    )
    return {"friends": [{"id": row["id"], "mutual": bool(row["mutual"])} for row in rows]}


class FriendRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    friend_id: int = Field(ge=2, le=2_147_483_647)  # the bot is everyone's friend
    add: bool


@router.post("/friend")
async def lazer_friend(args: FriendRequest) -> dict[str, object]:
    """Add or remove a friend, also for a player who is in the game right now."""
    if args.user_id == args.friend_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    players = app.state.sessions.players
    player = await players.from_cache_or_sql(id=args.user_id)
    friend = await players.from_cache_or_sql(id=args.friend_id)
    if player is None or friend is None or (args.add and friend.restricted):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if players.get(id=args.user_id) is None:
        await player.relationships_from_sql()  # not loaded for a player outside the game
    if args.add:
        player.blocks.discard(friend.id)
        await player.add_friend(friend)
    else:
        await player.remove_friend(friend)
    return await lazer_friends(FriendsRequest(user_id=args.user_id))


# --- maps -----------------------------------------------------------------

BSS_SET_ID_MIN = 1_073_741_824
BEATMAPS_PATH = Path.cwd() / ".data/osu"


class MapFileRequest(BaseModel):
    md5: str = Field(pattern=r"^[0-9a-f]{32}$")


@router.post("/map_file")
async def lazer_map_file(args: MapFileRequest) -> dict[str, object]:
    """The exact version of a map a play was made on; adds the map if it is new here."""
    bmap = await Beatmap.from_md5(args.md5)
    if bmap is None or not await ensure_osu_file_is_available(bmap.id, expected_md5=bmap.md5):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    content = await asyncio.to_thread((BEATMAPS_PATH / f"{bmap.id}.osu").read_bytes)
    if hashlib.md5(content).hexdigest() != args.md5:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return {
        "id": bmap.id,
        "status": int(bmap.status),
        "mode": int(bmap.mode),
        "osu": base64.b64encode(content).decode(),
    }


class BssMapsRequest(BaseModel):
    set_id: int | None = Field(None, ge=BSS_SET_ID_MIN, le=2_147_483_647)
    query: str = Field("", max_length=100)
    mode: int | None = Field(None, ge=0, le=3)
    owner_id: int | None = Field(None, ge=1, le=2_147_483_647)
    limit: int = Field(200, ge=1, le=500)


@router.post("/bss_maps")
async def lazer_bss_maps(args: BssMapsRequest) -> dict[str, object]:
    """Maps uploaded to this server; no mirror knows them."""
    where = "b.set_id >= :first"
    params: dict[str, object] = {"first": BSS_SET_ID_MIN, "limit": args.limit}
    if args.set_id is not None:
        where += " AND b.set_id = :set_id"
        params["set_id"] = args.set_id
    if args.mode is not None:
        where += " AND b.mode = :mode"
        params["mode"] = args.mode
    if args.owner_id is not None:
        where += " AND o.owner_id = :owner_id"
        params["owner_id"] = args.owner_id
    for i, word in enumerate(args.query.split()[:8]):
        word = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where += (
            f" AND CONCAT_WS(' ', b.artist, b.title, b.creator, b.version) LIKE :word{i}"
        )
        params[f"word{i}"] = f"%{word}%"
    rows = await app.state.services.database.fetch_all(
        f"SELECT {MAP_COLUMNS}, o.owner_id FROM maps b "
        f"LEFT JOIN bss_sets o ON o.set_id = b.set_id WHERE {where} "
        "ORDER BY b.set_id DESC, b.diff, b.id LIMIT :limit",
        params,
    )
    return {"maps": [dict(row) for row in rows]}


class FavouritesRequest(BaseModel):
    user_id: int = Field(ge=1, le=2_147_483_647)


@router.post("/favourites")
async def lazer_favourites(args: FavouritesRequest) -> dict[str, object]:
    """The same list as in the game, the newest first."""
    rows = await app.state.services.database.fetch_all(
        "SELECT setid FROM favourites WHERE userid = :user_id ORDER BY created_at DESC, setid DESC",
        {"user_id": args.user_id},
    )
    return {"sets": [row["setid"] for row in rows]}


class FavouriteRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    set_id: int = Field(ge=1, le=2_147_483_647)
    add: bool


@router.post("/favourite")
async def lazer_favourite(args: FavouriteRequest) -> dict[str, object]:
    params: dict[str, object] = {"user_id": args.user_id, "set_id": args.set_id}
    query = "DELETE FROM favourites WHERE userid = :user_id AND setid = :set_id"
    if args.add:
        query = (
            "INSERT IGNORE INTO favourites (userid, setid, created_at) "
            "VALUES (:user_id, :set_id, UNIX_TIMESTAMP())"
        )
    await app.state.services.database.execute(query, params)
    return await lazer_favourites(FavouritesRequest(user_id=args.user_id))


class CommentsRequest(BaseModel):
    set_id: int = Field(ge=1, le=2_147_483_647)
    limit: int = Field(100, ge=1, le=200)


@router.post("/comments")
async def lazer_comments(args: CommentsRequest) -> dict[str, object]:
    """Comments under every difficulty of a set, from the website and from the game."""
    rows = await app.state.services.database.fetch_all(
        "SELECT c.id, c.userid, c.comment, u.name, u.country, u.priv, b.version FROM comments c "
        "INNER JOIN users u ON u.id = c.userid "
        "LEFT JOIN maps b ON c.target_type = 'map' AND b.id = c.target_id "
        "WHERE u.priv & 1 AND ((c.target_type = 'map' AND b.set_id = :set_id) "
        "OR (c.target_type = 'song' AND c.target_id = :set_id)) "
        "ORDER BY c.id DESC LIMIT :limit",
        {"set_id": args.set_id, "limit": args.limit},
    )
    return {"comments": [dict(row) for row in rows]}


# --- saving scores --------------------------------------------------------


class SubmitRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    map_md5: str = Field(pattern=r"^[0-9a-f]{32}$")
    mode: int = Field(ge=0, le=3)
    mods: int = Field(ge=0, le=2_147_483_647)
    passed: bool
    score: int = Field(ge=0, le=2_147_483_647)
    max_combo: int = Field(ge=0, le=100_000)
    n300: int = Field(ge=0, le=100_000)
    n100: int = Field(ge=0, le=100_000)
    n50: int = Field(ge=0, le=100_000)
    ngeki: int = Field(ge=0, le=100_000)
    nkatu: int = Field(ge=0, le=100_000)
    nmiss: int = Field(ge=0, le=100_000)
    perfect: bool
    grade: Literal["XH", "X", "SH", "S", "A", "B", "C", "D", "F"]
    time_elapsed: int = Field(ge=0, le=86_400_000)
    # one per play, so the same play is never saved twice
    checksum: str = Field(pattern=r"^[0-9a-f]{32}$")
    # compressed frames, the same bytes stable sends; only for passed plays
    replay: str | None = None
    # played with cheat mods of the TSG client, for separate rankings
    cheat: bool = False
    # the score as lazer sees it, kept next to the stable numbers
    lazer: dict[str, Any] = Field(default_factory=dict)


@router.post("/submit")
async def lazer_submit(args: SubmitRequest) -> dict[str, object]:
    if not app.settings.LAZER_SCORES:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE)

    db = app.state.services.database
    player = await app.state.sessions.players.from_cache_or_sql(id=args.user_id)
    if player is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    bmap = await Beatmap.from_md5(args.map_md5)
    if bmap is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)

    try:
        replay = base64.b64decode(args.replay, validate=True) if args.replay else None
    except binascii.Error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY) from None

    row = args.model_dump(
        include={
            "mode", "mods", "score", "max_combo", "n300", "n100", "n50",
            "ngeki", "nkatu", "nmiss", "perfect", "grade",
        },
    ) | {"replay_md5": args.checksum}
    try:
        result = await save_replay_score(
            player, bmap, row, replay,
            played_at=datetime.now(), length_ms=args.time_elapsed, passed=args.passed,
            cheat=args.cheat,
        )
    except ApprovalError as e:
        # 409: this play is already saved
        raise HTTPException(e.http_status, detail=e.code) from None

    score_id = result["score_id"]
    try:
        await db.execute(
            "INSERT INTO lazer_scores (score_id, total_score, data) "
            "VALUES (:score_id, :total_score, :data)",
            {
                "score_id": score_id,
                "total_score": int(args.lazer.get("total_score") or 0),
                "data": json.dumps(args.lazer, separators=(",", ":")),
            },
        )
    except Exception as e:
        # the score itself is saved, only the note that it comes from lazer is lost
        log(f"[lazer] could not mark score {score_id}: {e!r}", Ansi.LRED)

    saved = await db.fetch_one(
        f"SELECT {SCORE_COLUMNS}, u.name, u.country, b.status map_status "
        "FROM scores s INNER JOIN users u ON u.id = s.userid "
        "INNER JOIN maps b ON b.md5 = s.map_md5 WHERE s.id = :id",
        {"id": score_id},
    )
    return {
        "score": _with_replay(saved),
        "map_id": bmap.id,
        "position": result["map_rank"],
        "medals": result["medals"],
    }
