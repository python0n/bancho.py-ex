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
import html
import json
import secrets
import time
from datetime import UTC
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
from app.constants.mods import Mods
from app.constants.privileges import Privileges
from app.logging import Ansi
from app.logging import log
from app.objects.beatmap import Beatmap
from app.objects.beatmap import BeatmapSet
from app.objects.beatmap import ensure_osu_file_is_available
from app.objects.score import Score
from app.repositories import users as users_repo
from app.usecases import lazer_bss
from app.usecases import lazer_chat
from app.usecases import lazer_matches
from app.usecases import lazer_multi
from app.usecases import lazer_presence
from app.usecases import lazer_spectate
from app.usecases import map_status
from app.usecases import duels
from app.usecases import passwords
from app.usecases import pp_history
from app.usecases import seasons
from app.usecases import training
from app.usecases import training_plan
from app.usecases import training_practice
from app.usecases.lazer_marks import lazer_mark
from app.usecases.notifications import notify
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
    "s.time_elapsed, s.perfect, s.pinned, "
    # the mods as picked in lazer, null for a score from stable
    "(SELECT JSON_EXTRACT(l.data, '$.mods') FROM lazer_scores l WHERE l.score_id = s.id) "
    "lazer_mods, "
    # the season of TSG!cheat it was played in
    "IF(s.mode >= 12, COALESCE((SELECT MAX(n.number) FROM seasons n WHERE n.kind = 'cheat' "
    "AND n.starts_at <= s.play_time), 0), NULL) season"
)
MAP_COLUMNS = (
    "b.id map_id, b.set_id, b.status map_status, b.md5, b.artist, b.title, b.version, "
    "b.creator, b.last_update, b.total_length, b.max_combo map_max_combo, b.plays, "
    "b.passes, b.mode map_mode, b.bpm, b.cs, b.ar, b.od, b.hp, b.diff"
)
# mods that do not split a "with these mods" leaderboard:
# TD, SD, RX, NC (always together with DT), AP, PF, V2
IGNORED_MODS = 4 | 32 | 128 | 512 | 8192 | 16384 | 1 << 29
MODES = (0, 1, 2, 3, 4, 5, 6, 8, 12, 13, 14, 15, 16, 17, 18)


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
        "pp": await pp_history.fetch(args.user_id, args.mode),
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
            "SELECT COUNT(*) FROM comments WHERE userid = :user_id "
            "AND target_type IN ('map', 'song')",
            params,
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


class PinRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    score_id: int = Field(ge=1, le=9_223_372_036_854_775_807)
    pin: bool


@router.post("/pin")
async def lazer_pin(args: PinRequest) -> dict[str, object]:
    """Pin a score to the profile or take it off, the same pins as on the website."""
    await _writer(args.user_id)
    database = app.state.services.database
    score = await database.fetch_one(
        "SELECT pinned FROM scores WHERE id = :score_id AND userid = :user_id AND status != 0",
        {"score_id": args.score_id, "user_id": args.user_id},
    )
    if score is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if bool(score["pinned"]) != args.pin:
        last = await database.fetch_val(
            "SELECT COALESCE(MAX(pin_order), 0) FROM scores WHERE userid = :user_id AND pinned = 1",
            {"user_id": args.user_id},
        )
        await database.execute(
            "UPDATE scores SET pinned = :pinned, pin_order = :place WHERE id = :score_id",
            {"pinned": int(args.pin), "place": last + 1 if args.pin else 0, "score_id": args.score_id},
        )
    return {"pinned": args.pin}


# --- notifications, the same ones as under the bell on the website --------

# older ones wait on the website, a pile of them would only cover the game
RECENT_NOTIFICATIONS = "created_at > NOW() - INTERVAL 7 DAY"


class NewestNotificationsRequest(BaseModel):
    user_ids: list[int] = Field(max_length=1000)


@router.post("/notifications_newest")
async def lazer_notifications_newest(args: NewestNotificationsRequest) -> dict[str, object]:
    """The newest unread one of each player, to see if there is anything to tell them."""
    if not args.user_ids:
        return {"newest": []}
    rows = await app.state.services.database.fetch_all(
        "SELECT user_id, MAX(id) id FROM notifications "
        f"WHERE user_id IN :user_ids AND `read` = 0 AND {RECENT_NOTIFICATIONS} GROUP BY user_id",
        {"user_ids": args.user_ids},
    )
    return {"newest": [dict(row) for row in rows]}


class NotificationsRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    limit: int = Field(10, ge=1, le=50)


@router.post("/notifications")
async def lazer_notifications(args: NotificationsRequest) -> dict[str, object]:
    rows = await app.state.services.database.fetch_all(
        "SELECT id, type, data, link, UNIX_TIMESTAMP(created_at) created_at FROM notifications "
        f"WHERE user_id = :user_id AND `read` = 0 AND {RECENT_NOTIFICATIONS} "
        "ORDER BY id DESC LIMIT :limit",
        args.model_dump(),
    )
    return {"notifications": [dict(row) for row in rows]}


class NotificationReadRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    notification_id: int = Field(ge=1, le=2_147_483_647)


@router.post("/notification_read")
async def lazer_notification_read(args: NotificationReadRequest) -> dict[str, object]:
    await app.state.services.database.execute(
        "UPDATE notifications SET `read` = 1 WHERE id = :notification_id AND user_id = :user_id",
        args.model_dump(),
    )
    return {}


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


async def _blocks(user_id: int) -> dict[str, object]:
    rows = await app.state.services.database.fetch_all(
        "SELECT r.user2 id FROM relationships r INNER JOIN users u ON u.id = r.user2 "
        "WHERE r.user1 = :user_id AND r.type = 'block' AND u.priv & 1",
        {"user_id": user_id},
    )
    return {"blocks": [row["id"] for row in rows]}


@router.post("/blocks")
async def lazer_blocks(args: FriendsRequest) -> dict[str, object]:
    return await _blocks(args.user_id)


class BlockRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    blocked_id: int = Field(ge=2, le=2_147_483_647)
    add: bool


@router.post("/block")
async def lazer_block(args: BlockRequest) -> dict[str, object]:
    """Block or unblock a player; the same list as in stable."""
    if args.user_id == args.blocked_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    players = app.state.sessions.players
    player = await players.from_cache_or_sql(id=args.user_id)
    blocked = await players.from_cache_or_sql(id=args.blocked_id)
    if player is None or blocked is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if players.get(id=args.user_id) is None:
        await player.relationships_from_sql()
    if args.add:
        player.friends.discard(blocked.id)  # a player is either a friend or blocked
        await player.add_block(blocked)
    else:
        await player.remove_block(blocked)
    return await _blocks(args.user_id)


# --- who is online --------------------------------------------------------


class OnlinePlayer(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    action: Literal[
        "idle", "afk", "playing", "editing", "modding", "testing", "watching", "lobby", "multiplaying",
    ] = "idle"
    text: str = Field("", max_length=300)
    map_id: int = Field(0, ge=0, le=2_147_483_647)
    mode: int = Field(0, ge=0, le=3)
    ip: str = Field("", max_length=45)
    # id of the player of stable they watch
    watching: int = Field(0, ge=0, le=2_147_483_647)
    # of the play, as far as stable knows them
    mods: int = Field(0, ge=0, le=2_147_483_647)


class OnlineRequest(BaseModel):
    online: list[OnlinePlayer] = Field(max_length=1000)


@router.post("/online")
async def lazer_online(args: OnlineRequest) -> dict[str, object]:
    online = await lazer_presence.sync([player.model_dump() for player in args.online])
    return {
        "online": online,
        "stable_watchers": {
            player.id: lazer_spectate.watchers_of(player)
            for player in app.state.sessions.players if player.lazer and player.spectators
        },
    }


class SpectatedPlay(BaseModel):
    host: int = Field(ge=1, le=2_147_483_647)
    action: Literal["start", "play", "passed", "failed", "quit"]
    map_id: int = Field(0, ge=0, le=2_147_483_647)
    map_md5: str = Field("", max_length=32)
    mode: int = Field(0, ge=0, le=3)
    mods: int = Field(0, ge=0, le=2_147_483_647)
    unsupported: str = Field("", max_length=200)
    frames: list[tuple[int, float, float, int]] = Field(default_factory=list, max_length=2000)
    score: dict[str, int] = Field(default_factory=dict)


@router.post("/spectated_play")
async def lazer_spectated_play(args: SpectatedPlay) -> dict[str, object]:
    """Frames of a lazer player for those who watch from stable."""
    host = app.state.sessions.players.get(id=args.host)
    if host is not None and host.lazer:
        lazer_spectate.pass_on(host, args.model_dump())
    return {}


# --- chat -----------------------------------------------------------------


class ChatRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)


class ChannelRequest(ChatRequest):
    channel_id: int = Field(ge=1, le=2_147_483_647)


class MessagesRequest(ChannelRequest):
    limit: int = Field(50, ge=1, le=100)


class MessageRequest(ChannelRequest):
    text: str = Field(max_length=2000)
    action: bool = False
    uuid: str = Field("", max_length=64)


class ReadRequest(ChannelRequest):
    message_id: int = Field(ge=0, le=2**62)


class ChatEventsRequest(BaseModel):
    after: int = Field(ge=0, le=2**62)
    wait: float = Field(20.0, ge=0, le=30)


@router.post("/chat_channels")
async def lazer_chat_channels(args: ChatRequest) -> dict[str, object]:
    return {"channels": await lazer_chat.channels(args.user_id)}


@router.post("/chat_joined")
async def lazer_chat_joined(args: ChatRequest) -> dict[str, object]:
    return {"channels": await lazer_chat.joined(args.user_id)}


@router.post("/chat_channel")
async def lazer_chat_channel(args: ChannelRequest) -> dict[str, object]:
    return {"channel": await lazer_chat.channel(args.user_id, args.channel_id)}


@router.post("/chat_join")
async def lazer_chat_join(args: ChannelRequest) -> dict[str, object]:
    return {"channel": await lazer_chat.join(args.user_id, args.channel_id)}


@router.post("/chat_leave")
async def lazer_chat_leave(args: ChannelRequest) -> dict[str, object]:
    await lazer_chat.leave(args.user_id, args.channel_id)
    return {}


@router.post("/chat_messages")
async def lazer_chat_messages(args: MessagesRequest) -> dict[str, object]:
    found = await lazer_chat.messages(args.user_id, args.channel_id, args.limit)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return {"messages": found}


@router.post("/chat_send")
async def lazer_chat_send(args: MessageRequest) -> dict[str, object]:
    try:
        return {
            "message": await lazer_chat.send(
                args.user_id, args.channel_id, args.text, args.action, args.uuid,
            ),
        }
    except lazer_chat.MessageRefused as e:
        return {"refused": str(e)}


# --- matches --------------------------------------------------------------


class MatchOpenRequest(BaseModel):
    user_id: int
    name: str = Field(max_length=200)


class MatchRequest(BaseModel):
    match_id: int | None = None


class MatchNameRequest(BaseModel):
    match_id: int
    name: str = Field(max_length=200)


class MatchEventRequest(BaseModel):
    match_id: int
    type: str = Field(max_length=32)
    user_id: int


class MatchGameRequest(BaseModel):
    match_id: int
    map_id: int
    md5: str = Field(pattern="^[0-9a-f]{32}$")
    mode: int = Field(ge=0, le=3)
    mods: int = Field(0, ge=0, lt=2**31)
    team_type: int = Field(0, ge=0, le=3)


class MatchScore(BaseModel):
    user_id: int
    score_id: int
    team: int = Field(0, ge=0, le=2)


class MatchGameEndRequest(BaseModel):
    game_id: int
    scores: list[MatchScore] = Field(default_factory=list, max_length=100)


@router.post("/match_open")
async def lazer_match_open(args: MatchOpenRequest) -> dict[str, int]:
    return {"match_id": await lazer_matches.open_match(args.user_id, args.name)}


@router.post("/match_name")
async def lazer_match_name(args: MatchNameRequest) -> dict[str, int]:
    await lazer_matches.rename(args.match_id, args.name)
    return {}


@router.post("/match_event")
async def lazer_match_event(args: MatchEventRequest) -> dict[str, int]:
    await lazer_matches.add_event(args.match_id, args.type, args.user_id)
    return {}


@router.post("/match_game")
async def lazer_match_game(args: MatchGameRequest) -> dict[str, int]:
    game_id = await lazer_matches.begin_game(
        args.match_id, args.map_id, args.md5, args.mode, args.mods, args.team_type,
    )
    return {"game_id": game_id}


@router.post("/match_game_end")
async def lazer_match_game_end(args: MatchGameEndRequest) -> dict[str, int]:
    await lazer_matches.end_game(args.game_id, [score.model_dump() for score in args.scores])
    return {}


@router.post("/match_close")
async def lazer_match_close(args: MatchRequest) -> dict[str, int]:
    """Without a number: every room, after a restart of the gateway."""
    await lazer_matches.close(args.match_id)
    return {}


class RoomMessageRequest(MessageRequest):
    match_id: int | None = None


@router.post("/chat_room_message")
async def lazer_chat_room_message(args: RoomMessageRequest) -> dict[str, object]:
    """A message in a multiplayer room of lazer, which only the gateway knows about."""
    try:
        return {
            "message": await lazer_chat.room_message(
                args.user_id, args.text, args.action, args.uuid, args.match_id,
            ),
        }
    except lazer_chat.MessageRefused as e:
        return {"refused": str(e)}


@router.post("/chat_read")
async def lazer_chat_read(args: ReadRequest) -> dict[str, object]:
    await lazer_chat.mark_read(args.user_id, args.channel_id, args.message_id)
    return {}


@router.post("/chat_events")
async def lazer_chat_events(args: ChatEventsRequest) -> dict[str, object]:
    """The gateway always waits here for new messages."""
    return await lazer_chat.events(args.after, args.wait)


# --- rooms shared with stable ---------------------------------------------


class RoomPlayer(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)


class RoomJoinRequest(RoomPlayer):
    room: int
    password: str = Field("", max_length=100)


class ChosenMap(BaseModel):
    map_id: int = Field(ge=1, le=2_147_483_647)
    md5: str = Field(pattern="^[0-9a-f]{32}$")
    mode: int = Field(ge=0, le=3)
    mods: int = Field(0, ge=0, lt=2**31)
    freemods: bool = False


class RoomCreateRequest(RoomPlayer, ChosenMap):
    name: str = Field(min_length=1, max_length=50)
    password: str = Field("", max_length=64)
    teams: bool = False
    size: int = Field(16, ge=2, le=16)


class RoomChangeRequest(RoomPlayer):
    name: str | None = Field(None, min_length=1, max_length=50)
    password: str | None = Field(None, max_length=64)
    teams: bool | None = None
    size: int | None = Field(None, ge=2, le=16)
    chosen: ChosenMap | None = None


class RoomActionRequest(RoomPlayer):
    action: str = Field(max_length=16)
    value: int = Field(0, ge=0, le=2_147_483_647)


class RoomTextRequest(RoomPlayer):
    text: str = Field(max_length=2000)
    action: bool = False
    uuid: str = Field("", max_length=64)


class RoomFrameRequest(RoomPlayer):
    time: int = Field(ge=-(2**31), lt=2**31)
    score: dict[str, int]


async def _room(coroutine: Any) -> dict[str, object]:
    try:
        return {"room": await coroutine}
    except lazer_multi.Refused as e:
        return {"refused": str(e)}


@router.post("/room_list")
async def lazer_room_list() -> dict[str, object]:
    return {"boot": lazer_chat.BOOT, "rooms": lazer_multi.everything()}


@router.post("/room_join")
async def lazer_room_join(args: RoomJoinRequest) -> dict[str, object]:
    return await _room(lazer_multi.join(args.user_id, args.room, args.password))


@router.post("/room_create")
async def lazer_room_create(args: RoomCreateRequest) -> dict[str, object]:
    return await _room(lazer_multi.create(**args.model_dump()))


@router.post("/room_change")
async def lazer_room_change(args: RoomChangeRequest) -> dict[str, object]:
    return await _room(lazer_multi.change(**args.model_dump()))


@router.post("/room_do")
async def lazer_room_do(args: RoomActionRequest) -> dict[str, object]:
    return await _room(lazer_multi.do(args.user_id, args.action, args.value))


@router.post("/room_say")
async def lazer_room_say(args: RoomTextRequest) -> dict[str, object]:
    try:
        return {
            "message": await lazer_chat.send_to_match(
                args.user_id, args.text, args.action, args.uuid,
            ),
        }
    except lazer_chat.MessageRefused as e:
        return {"refused": str(e)}


class InviteRequest(RoomPlayer):
    target_id: int = Field(ge=1, le=2_147_483_647)
    name: str = Field(max_length=100)


@router.post("/invite_only_lazer")
async def lazer_invite_only_lazer(args: InviteRequest) -> dict[str, object]:
    try:
        return {"message": lazer_multi.invite_only_lazer(args.user_id, args.target_id, args.name)}
    except lazer_multi.Refused as e:
        return {"refused": str(e)}


@router.post("/room_frame")
async def lazer_room_frame(args: RoomFrameRequest) -> dict[str, object]:
    await lazer_multi.frame(args.user_id, args.time, args.score)
    return {}


# --- clans ----------------------------------------------------------------


class ClanRequest(BaseModel):
    clan_id: int = Field(0, ge=0, le=2_147_483_647)
    tag: str = Field("", max_length=6)
    mode: int = Field(0, ge=0, le=8)


@router.post("/clan")
async def lazer_clan(args: ClanRequest) -> dict[str, object]:
    """A clan with its members, counted like on its page on the website."""
    database = app.state.services.database
    clan = await database.fetch_one(
        "SELECT id, name, tag, owner, created_at FROM clans WHERE "
        + ("id = :key" if args.clan_id else "tag = :key"),
        {"key": args.clan_id or args.tag},
    )
    if clan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    members = await database.fetch_all(
        "SELECT u.id, u.name, u.country, u.priv, u.latest_activity, COALESCE(s.pp, 0) pp, "
        "COALESCE(s.rscore, 0) rscore, COALESCE(s.plays, 0) plays FROM users u "
        "LEFT JOIN stats s ON s.id = u.id AND s.mode = :mode "
        "WHERE u.clan_id = :clan_id AND u.priv & 1 ORDER BY pp DESC, u.id LIMIT 200",
        {"clan_id": clan["id"], "mode": args.mode},
    )
    total = await database.fetch_one(
        "SELECT x.place FROM (SELECT c.id, RANK() OVER (ORDER BY COALESCE(SUM(s.pp), 0) DESC) place "
        "FROM clans c LEFT JOIN users u ON u.clan_id = c.id "
        "LEFT JOIN stats s ON s.id = u.id AND s.mode = :mode GROUP BY c.id) x WHERE x.id = :clan_id",
        {"clan_id": clan["id"], "mode": args.mode},
    )
    return {
        "id": clan["id"], "name": clan["name"], "tag": clan["tag"], "owner": clan["owner"],
        "created_at": clan["created_at"].isoformat(),
        "rank": total["place"] if total is not None else None,
        "members": [
            {**{key: row[key] for key in ("id", "name", "country", "priv", "latest_activity")},
             "pp": int(row["pp"]), "rscore": int(row["rscore"]), "plays": int(row["plays"])}
            for row in members
        ],
    }


# --- tags of maps ---------------------------------------------------------


class MapTagsRequest(BaseModel):
    user_id: int = Field(0, ge=0, le=2_147_483_647)
    map_ids: list[int] = Field(max_length=500)


@router.post("/map_tags")
async def lazer_map_tags(args: MapTagsRequest) -> dict[str, object]:
    """Votes for tags of difficulties, and which ones are of the asking player."""
    if not args.map_ids:
        return {"tags": []}
    rows = await app.state.services.database.fetch_all(
        "SELECT t.map_id, t.tag_id, COUNT(*) votes, CAST(SUM(t.userid = :user_id) AS SIGNED) own "
        "FROM lazer_map_tags t INNER JOIN users u ON u.id = t.userid "
        "WHERE t.map_id IN :map_ids AND u.priv & 1 GROUP BY t.map_id, t.tag_id "
        "ORDER BY votes DESC, t.tag_id",
        {"user_id": args.user_id, "map_ids": args.map_ids},
    )
    return {
        "tags": [
            {"map_id": row["map_id"], "tag_id": row["tag_id"], "votes": row["votes"], "own": bool(row["own"])}
            for row in rows
        ],
    }


class TaggedSetsRequest(BaseModel):
    tag_id: int = Field(ge=1, le=100_000)
    limit: int = Field(50, ge=1, le=100)
    offset: int = Field(0, ge=0, le=100_000)


@router.post("/tagged_sets")
async def lazer_tagged_sets(args: TaggedSetsRequest) -> dict[str, object]:
    """Sets with a tag, most votes first."""
    rows = await app.state.services.database.fetch_all(
        "SELECT m.set_id, COUNT(*) votes FROM lazer_map_tags t INNER JOIN maps m ON m.id = t.map_id "
        "INNER JOIN users u ON u.id = t.userid WHERE t.tag_id = :tag_id AND u.priv & 1 "
        "GROUP BY m.set_id ORDER BY votes DESC, m.set_id DESC LIMIT :limit OFFSET :offset",
        args.model_dump(),
    )
    return {"sets": [row["set_id"] for row in rows]}


class MapTagRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    map_id: int = Field(ge=1, le=2_147_483_647)
    tag_id: int = Field(ge=1, le=100_000)
    add: bool


async def _writer(user_id: int) -> users_repo.User:
    """A player who may write something others will see."""
    user = await users_repo.fetch_one(id=user_id)
    if user is None or not user["priv"] & Privileges.UNRESTRICTED:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if user["silence_end"] > time.time():
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="silenced")
    return user


@router.post("/map_tag")
async def lazer_map_tag(args: MapTagRequest) -> dict[str, object]:
    await _writer(args.user_id)
    database = app.state.services.database
    values = {"map_id": args.map_id, "user_id": args.user_id, "tag_id": args.tag_id}
    if args.add:
        # only somebody who passed the map knows what is in it
        passed = await database.fetch_val(
            "SELECT 1 FROM scores s INNER JOIN maps m ON m.md5 = s.map_md5 "
            "WHERE m.id = :map_id AND s.userid = :user_id AND s.status > 0 LIMIT 1",
            {"map_id": args.map_id, "user_id": args.user_id},
        )
        if not passed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="not_passed")
        await database.execute(
            "INSERT IGNORE INTO lazer_map_tags (map_id, userid, tag_id) VALUES (:map_id, :user_id, :tag_id)",
            values,
        )
    else:
        await database.execute(
            "DELETE FROM lazer_map_tags WHERE map_id = :map_id AND userid = :user_id AND tag_id = :tag_id",
            values,
        )
    return {}


# --- what players send in: reports, errors of the game, screenshots -------


class ReportRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    target_type: Literal["user", "comment", "message"]
    target_id: int = Field(ge=1, le=9_223_372_036_854_775_807)
    reason: str = Field(max_length=32)
    comment: str = Field("", max_length=1000)


@router.post("/report")
async def lazer_report(args: ReportRequest) -> dict[str, object]:
    """For the staff, they see it in the panel on the website (/ap/lazer)."""
    user = await users_repo.fetch_one(id=args.user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    database = app.state.services.database
    recent = await database.fetch_val(
        "SELECT COUNT(*) FROM lazer_reports WHERE reporter = :user_id "
        "AND created_at > NOW() - INTERVAL 1 HOUR",
        {"user_id": args.user_id},
    )
    if recent >= 10:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS)
    reported, text = 0, ""
    if args.target_type == "user":
        reported = await database.fetch_val("SELECT id FROM users WHERE id = :id", {"id": args.target_id}) or 0
    elif args.target_type == "comment":
        row = await database.fetch_one("SELECT userid, comment FROM comments WHERE id = :id", {"id": args.target_id})
        if row is not None:
            reported, text = row["userid"], row["comment"]
    if not reported:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    await database.execute(
        "INSERT INTO lazer_reports (reporter, reported, target_type, target_id, target_text, reason, comment) "
        "VALUES (:reporter, :reported, :target_type, :target_id, :target_text, :reason, :comment)",
        {
            "reporter": args.user_id, "reported": reported, "target_type": args.target_type,
            "target_id": args.target_id, "target_text": text, "reason": args.reason, "comment": args.comment,
        },
    )
    log(f"{user['name']} reported player {reported} ({args.reason}).", Ansi.LYELLOW)
    return {}


class ErrorRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    fingerprint: str = Field(pattern=r"^[0-9a-f]{32}$")
    type: str = Field(max_length=200)
    message: str = Field("", max_length=1000)
    stack: str = Field("", max_length=16_000)
    context: str = Field("", max_length=4_000)
    version: str = Field("", max_length=64)
    system: str = Field("", max_length=128)
    crash: bool = False


@router.post("/error")
async def lazer_error(args: ErrorRequest) -> dict[str, object]:
    """The same error is one row, however many times and to however many players it happens."""
    database = app.state.services.database
    values = args.model_dump()
    async with database.transaction():
        await database.execute(
            "INSERT INTO lazer_errors (fingerprint, type, message, stack, context, version, first_version, "
            "`system`, crash, last_user) VALUES (:fingerprint, :type, :message, :stack, :context, :version, "
            ":version, :system, :crash, :user_id) ON DUPLICATE KEY UPDATE occurrences = occurrences + 1, "
            # back after it was marked as fixed, in a version that should not have it
            "state = IF(state = 'fixed' AND version <> VALUES(version), 'open', state), "
            "message = VALUES(message), stack = VALUES(stack), context = VALUES(context), "
            "version = VALUES(version), `system` = VALUES(`system`), crash = crash OR VALUES(crash), "
            "last_user = VALUES(last_user), last_seen = NOW()",
            values,
        )
        await database.execute(
            "INSERT IGNORE INTO lazer_error_users (error_id, userid) "
            "SELECT id, :user_id FROM lazer_errors WHERE fingerprint = :fingerprint",
            {"user_id": args.user_id, "fingerprint": args.fingerprint},
        )
    return {}


class ScreenshotRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    image: str = Field(max_length=6 * 1024 * 1024)


@router.post("/screenshot")
async def lazer_screenshot(args: ScreenshotRequest) -> dict[str, object]:
    """Kept together with the ones from stable, under the same kind of address."""
    await _writer(args.user_id)
    try:
        image = base64.b64decode(args.image, validate=True)
    except binascii.Error as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY) from e
    if len(image) > 4 * 1024 * 1024 or image[:3] != b"\xff\xd8\xff" or image[-2:] != b"\xff\xd9":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    redis = app.state.services.redis
    key = f"bancho:lazer:screenshots:{args.user_id}"
    if await redis.incr(key) == 1:
        await redis.expire(key, 3600)
    elif int(await redis.get(key) or 0) > 30:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS)
    while (path := SCREENSHOTS_PATH / f"{secrets.token_urlsafe(6)}.jpeg").exists():
        pass
    await asyncio.to_thread(path.write_bytes, image)
    return {"url": f"https://osu.{app.settings.DOMAIN}/ss/{path.name}"}


# --- training center -------------------------------------------------------


class TrainingPlay(BaseModel):
    replay: str = Field(pattern=r"^[0-9a-f]{32}$")
    map_md5: str = Field(pattern=r"^[0-9a-f]{32}$")
    played_at: int
    score: int
    max_combo: int
    misses: int
    data: str | None = Field(None, max_length=2000)


class TrainingImportRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    plays: list[TrainingPlay] = Field(max_length=200)


class TrainingPlaycountsRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    plays: dict[str, int] = Field(max_length=400)


class TrainingProfileRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    ask: bool = False


@router.post("/training_known")
async def lazer_training_known(args: TrainingProfileRequest) -> dict[str, object]:
    return {"replays": await training.known(args.user_id)}


@router.post("/training_import")
async def lazer_training_import(args: TrainingImportRequest) -> dict[str, int]:
    plays: list[training.ImportedPlay] = [
        {
            "replay": play.replay,
            "map_md5": play.map_md5,
            "played_at": play.played_at,
            "score": play.score,
            "max_combo": play.max_combo,
            "misses": play.misses,
            "data": play.data,
        }
        for play in args.plays
    ]
    if not all(map(training.valid_play, plays)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    return await training.save(args.user_id, plays)


@router.post("/training_playcounts")
async def lazer_training_playcounts(args: TrainingPlaycountsRequest) -> dict[str, object]:
    if not training.valid_playcounts(args.plays):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    await training.save_playcounts(args.user_id, args.plays)
    return {}


class TrainingPlanChange(BaseModel):
    task: Literal["reach", "small", "stay", "streams"]
    harder: int = Field(0, ge=-10, le=10)
    seed: int = Field(0, ge=0, le=1_000_000)


class TrainingPlanRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    harder: int = Field(0, ge=-10, le=10)
    seed: int = Field(0, ge=0, le=1_000_000)
    changes: list[TrainingPlanChange] = Field([], max_length=4)


class TrainingTickRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    task: Literal["reach", "small", "stay", "streams"]
    done: bool


@router.post("/training_plan")
async def lazer_training_plan(args: TrainingPlanRequest) -> dict[str, object]:
    return await training_plan.plan(
        args.user_id, harder=args.harder, seed=args.seed, now=datetime.now(UTC),
        changes={change.task: (change.harder, change.seed) for change in args.changes},
    )


class TrainingPracticeRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    skill: Literal[
        "jumps", "flow", "control", "streams", "speed", "bursts", "finger", "alt", "tech", "precision", "reading",
    ] | None = None
    mods: list[Literal["EZ", "HD", "HR", "DT"]] = Field(default=[], max_length=4)
    harder: int = Field(0, ge=-20, le=20)
    seed: int = Field(0, ge=0, le=1_000_000)


@router.post("/training_practice")
async def lazer_training_practice(args: TrainingPracticeRequest) -> dict[str, object]:
    if {"EZ", "HR"} <= set(args.mods):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    return await training_practice.practice(
        args.user_id, skill=args.skill, mods=Mods.from_modstr("".join(args.mods)), harder=args.harder,
        seed=args.seed, now=datetime.now(UTC),
    )


@router.post("/training_tick")
async def lazer_training_tick(args: TrainingTickRequest) -> dict[str, object]:
    await training_plan.tick(args.user_id, args.task, done=args.done, now=datetime.now(UTC))
    return {}


class DuelPlayerRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)


class DuelMapRequest(BaseModel):
    stars: float = Field(ge=0, le=20)
    length: tuple[int, int]  # seconds, from and to
    without_sets: list[int] = Field([], max_length=200)
    only_maps: list[int] = Field([], max_length=10_000)


class DuelGhostRequest(BaseModel):
    user_id: int = Field(ge=3, le=2_147_483_647)
    ghost: Literal["fullcombo", "retry", "afk", "farm", "energy", "sniper", "choke", "teacher", "sleep"]


class DuelMapPlayed(BaseModel):
    user_id: int
    hit_user_id: int
    map_id: int
    score_id: int | None
    round: int
    power: int
    mods: str = Field(max_length=16)
    misses: int
    missed: float
    passed: bool
    gained: int
    accuracy: float | None = None
    max_combo: int | None = None


class DuelRequest(BaseModel):
    challenger_id: int
    boss_id: int
    winner_id: int
    reason: str = Field(max_length=16)
    total: bool
    rounds: int
    story_level: int | None
    offered: list[str]
    started_at: datetime
    ended_at: datetime
    log: list[dict[str, object]]
    maps: list[DuelMapPlayed]


class SeasonRequest(BaseModel):
    kind: Literal["cheat", "tilt"]
    season: int | None = Field(None, ge=0, le=100_000)  # the one which is on when it is left out
    mode: int = Field(12, ge=12, le=18)
    limit: int = Field(50, ge=1, le=101)
    offset: int = Field(0, ge=0, le=100_000)


@router.post("/season_ranking")
async def lazer_season_ranking(args: SeasonRequest) -> dict[str, object]:
    """Seasons of this kind and the ranking of one; `rows` is null for the cheat season which is on, that is the leaderboard."""
    every = await seasons.every(args.kind)
    chosen = next((s for s in every if (s["now"] if args.season is None else s["number"] == args.season)), None)
    if chosen is None:
        return {"seasons": every, "season": None, "rows": []}
    if args.kind == seasons.TILT:
        rows = await seasons.tilt_ranking(chosen, args.limit)
    elif chosen["now"]:
        rows = None
    else:
        rows = await seasons.cheat_ranking(chosen["number"], args.mode, args.limit, args.offset)
    return {"seasons": every, "season": chosen["number"], "rows": rows}


@router.post("/duel_player")
async def lazer_duel_player(args: DuelPlayerRequest) -> dict[str, object]:
    return await duels.player(args.user_id)


@router.post("/duel_map")
async def lazer_duel_map(args: DuelMapRequest) -> dict[str, object]:
    return {"map": await duels.find_map(args.stars, args.length, args.without_sets, args.only_maps)}


@router.post("/duel_save")
async def lazer_duel_save(args: DuelRequest) -> dict[str, object]:
    maps = [duels.PlayedMap(**played.model_dump()) for played in args.maps]  # type: ignore[typeddict-item]
    return {"id": await duels.save(**args.model_dump(exclude={"maps"}), maps=maps)}


@router.post("/duel_ghost")
async def lazer_duel_ghost(args: DuelGhostRequest) -> dict[str, object]:
    story = await duels.take_ghost(args.user_id, args.ghost)
    if story is None:
        raise HTTPException(status.HTTP_409_CONFLICT)
    return story


@router.post("/training_clear")
async def lazer_training_clear(args: TrainingProfileRequest) -> dict[str, object]:
    await training.clear(args.user_id)
    return {}


@router.post("/training_profile")
async def lazer_training_profile(args: TrainingProfileRequest) -> dict[str, object]:
    if args.ask:
        await training.ask(args.user_id)
    return await training.profile(args.user_id)


# --- maps -----------------------------------------------------------------

BSS_SET_ID_MIN = 1_073_741_824
BEATMAPS_PATH = Path.cwd() / ".data/osu"
SCREENSHOTS_PATH = Path.cwd() / ".data/ss"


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


class SetStatusesRequest(BaseModel):
    set_id: int = Field(ge=1, le=2_147_483_647)


@router.post("/set_statuses")
async def lazer_set_statuses(args: SetStatusesRequest) -> dict[str, dict[int, int]]:
    """The status of every difficulty of a set at once; empty when there is no such set."""
    bmap_set = await BeatmapSet.from_bsid(args.set_id)
    maps = bmap_set.maps if bmap_set is not None else []
    return {"statuses": {bmap.id: int(bmap.status) for bmap in maps}}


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


class BssPrepareRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    set_id: int | None = Field(None, ge=1, le=2_147_483_647)
    keep: list[int] = Field(default_factory=list, max_length=256)
    create: int = Field(0, ge=0, le=256)


async def _uploader(user_id: int) -> Any:
    player = await app.state.sessions.players.from_cache_or_sql(id=user_id)
    if player is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return player


@router.post("/bss_prepare")
async def lazer_bss_prepare(args: BssPrepareRequest) -> dict[str, object]:
    """Ids for a map which is about to be uploaded from the editor."""
    try:
        return await lazer_bss.reserve(
            await _uploader(args.user_id), args.set_id, args.keep, args.create,
        )
    except lazer_bss.UploadRefused as e:
        return {"refused": str(e)}


@router.post("/bss_upload")
async def lazer_bss_upload(request: Request) -> dict[str, object]:
    """The files of a map: the fields are in `info`, a package in `archive` or changed files
    in `file0`, `file1`... with their names in `info`."""
    async with request.form(max_files=lazer_bss.bss.BSS_MAX_FILES + 1) as form:
        info = json.loads(str(form["info"]))
        archive = await form["archive"].read() if "archive" in form else None
        changed = [
            (str(name), await form[f"file{i}"].read()) for i, name in enumerate(info["changed"])
        ]
    try:
        await lazer_bss.upload(
            await _uploader(int(info["user_id"])), int(info["set_id"]),
            archive, changed, [str(name) for name in info["deleted"]],
        )
    except lazer_bss.UploadRefused as e:
        return {"refused": str(e)}
    return {}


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


class MapStatusRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    # one of them: a single difficulty or the whole set
    map_id: int | None = Field(None, ge=1, le=2_147_483_647)
    set_id: int | None = Field(None, ge=1, le=2_147_483_647)
    status: Literal[0, 2, 3, 4, 5]


@router.post("/map_status")
async def lazer_map_status(args: MapStatusRequest) -> dict[str, object]:
    user = await _writer(args.user_id)
    if not user["priv"] & Privileges.NOMINATOR:
        raise HTTPException(status.HTTP_403_FORBIDDEN)
    if (args.map_id is None) == (args.set_id is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    result = await map_status.change(
        user["id"], user["name"], args.status, map_id=args.map_id, set_id=args.set_id,
    )
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return result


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


class CommentRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    set_id: int = Field(ge=1, le=2_147_483_647)
    message: str = Field(min_length=1, max_length=80)


@router.post("/comment")
async def lazer_comment(args: CommentRequest) -> dict[str, object]:
    """A comment under a set: the website has them per difficulty, so it goes to the hardest one."""
    user = await _writer(args.user_id)
    # saved the way the website does it
    message = html.escape(" ".join(args.message.split()), quote=False)
    if not message or len(message) > 80:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY)
    database = app.state.services.database
    recent = await database.fetch_val(
        "SELECT COUNT(*) FROM comments WHERE userid = :user_id AND comment = :comment "
        "AND target_id IN (SELECT id FROM maps WHERE set_id = :set_id)",
        {"user_id": args.user_id, "comment": message, "set_id": args.set_id},
    )
    redis = app.state.services.redis
    key = f"bancho:lazer:comments:{args.user_id}"
    if recent or (await redis.incr(key)) > 10:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS)
    await redis.expire(key, 300)
    bmap = await database.fetch_one(
        "SELECT m.id, m.artist, m.title, m.version, b.owner_id FROM maps m "
        "LEFT JOIN bss_sets b ON b.set_id = m.set_id WHERE m.set_id = :set_id "
        "ORDER BY m.diff DESC, m.id LIMIT 1",
        {"set_id": args.set_id},
    )
    if bmap is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    comment_id = await database.execute(
        "INSERT INTO comments (target_id, target_type, userid, time, comment) "
        "VALUES (:map_id, 'map', :user_id, 0, :comment)",
        {"map_id": bmap["id"], "user_id": args.user_id, "comment": message},
    )
    if bmap["owner_id"] and args.set_id >= BSS_SET_ID_MIN and bmap["owner_id"] != args.user_id:
        await notify(
            bmap["owner_id"], "map_comment",
            {"user": user["name"], "map": f"{bmap['artist']} - {bmap['title']} [{bmap['version']}]"},
            f"/b/{bmap['id']}",
        )
    return {"id": comment_id}


class CommentDeleteRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    comment_id: int = Field(ge=1, le=2_147_483_647)


@router.post("/comment_delete")
async def lazer_comment_delete(args: CommentDeleteRequest) -> dict[str, object]:
    """Only their own."""
    values = {"comment_id": args.comment_id, "user_id": args.user_id}
    where = "FROM comments WHERE id = :comment_id AND userid = :user_id"
    if await app.state.services.database.fetch_val(f"SELECT 1 {where}", values) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    await app.state.services.database.execute(f"DELETE {where}", values)
    return {}


# --- saving scores --------------------------------------------------------


class SubmitRequest(BaseModel):
    user_id: int = Field(ge=2, le=2_147_483_647)
    map_md5: str = Field(pattern=r"^[0-9a-f]{32}$")
    mode: int = Field(ge=0, le=3)
    mods: int = Field(ge=0, le=2_147_483_647)
    passed: bool
    # score v1 of a marathon at 26 stars goes over 32 bits, see MAX_STABLE_SCORE for stable
    score: int = Field(ge=0, le=1_000_000_000_000)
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
    # False with mods that do not count: no pp, not on leaderboards
    ranked: bool = True
    # only for DT and HT at a speed of their own
    speed: float | None = Field(None, ge=0.5, le=2.0)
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
            cheat=args.cheat, unranked=not args.ranked, speed=args.speed,
            lazer=lazer_mark(args.lazer | ({"speed": args.speed} if args.speed else {})),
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
                "data": json.dumps(
                    args.lazer | ({"speed": args.speed} if args.speed else {}),
                    separators=(",", ":"),
                ),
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
