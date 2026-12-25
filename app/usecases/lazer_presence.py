"""Players of the lazer client on the list of online players.

The gateway (tsg-lazer) sends everybody who is connected to it every few seconds and gets
back who else is here. A lazer player is a session like any other, only nothing reads what
is sent to it, so stable, the website and the Discord bot see them without knowing about lazer.
"""

from __future__ import annotations

import asyncio
import time
from datetime import date
from typing import Any

import app.packets
import app.state
from app.constants.gamemodes import GameMode
from app.constants.mods import Mods
from app.logging import Ansi
from app.logging import log
from app.objects.player import Action
from app.objects.player import Player
from app.repositories import ingame_logins as logins_repo
from app.usecases import lazer_chat
from app.usecases import lazer_sessions
from app.usecases import lazer_spectate

ACTIONS = {
    "idle": Action.Idle,
    "afk": Action.Afk,
    "playing": Action.Playing,
    "editing": Action.Editing,
    "modding": Action.Modding,
    "testing": Action.Testing,
    "watching": Action.Watching,
    "lobby": Action.Lobby,
    "multiplaying": Action.Multiplaying,
}

# how often a long play counts as activity on the profile, in seconds
ACTIVITY_INTERVAL = 60
# a connection lost for less than this is still the same login, in seconds
RECONNECT_TIME = 300

_lock = asyncio.Lock()
_last_activity: dict[int, float] = {}
_left: dict[int, float] = {}  # when a player was last seen here


async def announce(message: str) -> int:
    """A message for everybody online, as a notification for players of lazer; how many got it.

    The packet of stable goes nowhere for them. The gateway looks for new notifications every
    few seconds and shows them in the game, and the website has them under the bell.
    """
    from app.usecases.notifications import notify

    players = [player for player in app.state.sessions.players if getattr(player, "lazer", False)]
    for player in players:
        await notify(player.id, "announcement", {"text": message[:500]})
    return len(players)


async def _log_in(user_id: int) -> Player | None:
    from app.api.ircserver.ircserver import main_session

    sessions = app.state.sessions.players
    player = await lazer_sessions.load(user_id)
    if player is None:
        lazer_sessions.drop(user_id)
        return None
    current = main_session(user_id)
    if current is not None:  # logged in somewhere else in the meantime
        return current
    player = lazer_sessions.come_back(user_id) or player
    sessions.append(player)
    if app.metrics.enabled:
        app.metrics.increment("ex_online_players")
    if app.state.services.datadog:
        app.state.services.datadog.increment("bancho.online_players")  # type: ignore[no-untyped-call]
    sessions.enqueue(app.packets.user_presence(player) + app.packets.user_stats(player))
    player.update_latest_activity_soon()
    return player


async def _note_login(user_id: int, ip: str) -> None:
    """The same list of logins as for stable: the counter on the website and in the panel."""
    if time.monotonic() - _left.get(user_id, -RECONNECT_TIME) < RECONNECT_TIME:
        return
    try:
        # the gateway does not know the version of the client, only that it is lazer
        await logins_repo.create(user_id=user_id, ip=ip, osu_ver=date.today(), osu_stream="lazer")
    except Exception as e:
        log(f"[lazer] could not save the login of {user_id}: {e!r}", Ansi.LRED)


async def _map_md5(map_id: int) -> str:
    if not map_id:
        return ""
    return await app.state.services.database.fetch_val(
        "SELECT md5 FROM maps WHERE id = :id", {"id": map_id},
    ) or ""


async def _set_status(
    player: Player, action: Action, text: str, map_id: int, mode: int, mods: int,
) -> bool:
    """Returns whether anything changed."""
    status = player.status
    game_mode = GameMode(mode)
    if (
        (status.action, status.info_text, status.map_id, status.mode, status.mods)
        == (action, text, map_id, game_mode, mods)
    ):
        return False
    md5 = status.map_md5 if status.map_id == map_id else await _map_md5(map_id)
    if game_mode not in player.stats:
        return False
    status.action, status.info_text, status.map_id = action, text, map_id
    status.mode, status.map_md5, status.mods = game_mode, md5, Mods(mods)
    app.state.sessions.players.enqueue(app.packets.user_stats(player))
    return True


def _note_activity(player: Player, changed: bool) -> None:
    """Last activity on the profile: doing something else, or still playing.

    A client left open does not count, nor does going away from it.
    """
    action = player.status.action
    if action is Action.Afk or (action is Action.Idle and not changed):
        return
    now = time.monotonic()
    if not changed and now - _last_activity.get(player.id, -ACTIVITY_INTERVAL) < ACTIVITY_INTERVAL:
        return
    _last_activity[player.id] = now
    player.update_latest_activity_soon()


async def _watch_beside(user_id: int, host_id: int) -> None:
    """The same for somebody who has also stable or the website chat open."""
    player = await lazer_sessions.get_or_create(user_id) if host_id else lazer_sessions.get(user_id)
    if player is not None and host_id != user_id:
        await lazer_spectate.watch(player, host_id)


async def sync(online: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make the sessions match who plays on lazer; returns the players who are elsewhere."""
    from app.api.ircserver.ircserver import main_session

    sessions = app.state.sessions.players
    wanted = {entry["user_id"]: entry for entry in online}
    async with _lock:
        for player in list(sessions):
            if player.lazer and player.id not in wanted:
                player.logout()
                _left[player.id] = time.monotonic()
        lazer_sessions.tidy(set(wanted))
        for user_id, entry in wanted.items():
            session = main_session(user_id)
            if session is None:
                session = await _log_in(user_id)
                if session is not None and session.lazer:
                    await _note_login(user_id, entry["ip"])
            # what the game client shows matters more, the website chat or IRC shows nothing
            if session is not None and not session.lazer:
                await _watch_beside(user_id, entry["watching"])
            if session is None or session.is_bot_client or session.client_details is not None:
                continue
            if session.lazer:
                session.last_recv_time = time.time()
                await lazer_spectate.watch(session, entry["watching"])
            changed = await _set_status(
                session, ACTIONS[entry["action"]], entry["text"], entry["map_id"], entry["mode"],
                entry["mods"],
            )
            _note_activity(session, changed)
        await lazer_chat.sync(set(wanted))
        lazer_spectate.forget(set(wanted))
    return [
        {
            "id": player.id,
            "action": player.status.action.name.lower(),
            "text": player.status.info_text,
            "map_id": player.status.map_id,
            "mode": player.status.mode.as_vanilla,
        }
        for player in sessions
        if not (player.lazer or player.is_bot_client or player.is_tourney_client or player.restricted)
    ]
