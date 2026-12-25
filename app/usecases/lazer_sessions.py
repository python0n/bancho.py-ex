"""Lazer open next to stable, the website chat or IRC on the same account.

One account is one player on the list of online players. When something else of theirs is
open, lazer does not need to be on that list: only a multiplayer room or watching a play of
somebody in stable needs a session. It is kept here, so opening one client never ends what
the player is doing in the other.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import app.state

if TYPE_CHECKING:
    from app.objects.player import Player

_aside: dict[int, Player] = {}


def _ignore(data: bytes) -> None:
    """There is no client that would read it."""


async def load(user_id: int) -> Player | None:
    """A new session of lazer, not on any list yet; None for restricted players."""
    player = await app.state.sessions.players.get_sql(id=user_id)
    if player is None or player.restricted:
        return None
    player.lazer = True
    player.enqueue = _ignore  # type: ignore[method-assign]
    player.login_time = player.last_recv_time = time.time()
    await player.stats_from_sql_full()
    await player.relationships_from_sql()
    return player


def get(user_id: int) -> Player | None:
    """The session of lazer, on the list of online players or next to it."""
    from app.api.ircserver.ircserver import main_session

    player = _aside.get(user_id)
    if player is not None:
        return player
    player = main_session(user_id)
    return player if player is not None and player.lazer else None


async def get_or_create(user_id: int) -> Player | None:
    player = get(user_id)
    if player is None:
        player = await load(user_id)
        if player is not None:
            _aside.setdefault(user_id, player)
    return get(user_id)


def keep(player: Player) -> None:
    """Called when the player has joined something, the session could have been dropped just before."""
    if player not in app.state.sessions.players:
        _aside[player.id] = player


def step_aside(player: Player) -> None:
    """The same account logs in somewhere else, which now becomes the session on the list."""
    if player.match is None and player.spectating is None:
        player.logout()
        return
    for channel in list(player.channels):
        if not channel.instance:
            player.leave_channel(channel, kick=False)
    app.state.sessions.players.remove(player)
    if app.metrics.enabled:
        app.metrics.decrement("ex_online_players")
    if app.state.services.datadog:
        app.state.services.datadog.decrement("bancho.online_players")  # type: ignore[no-untyped-call]
    _aside[player.id] = player


def after_login(player: Player) -> None:
    """Lazer may have got on the list while the login somewhere else was going on."""
    for other in list(app.state.sessions.players):
        if other.id == player.id and other.lazer and other is not player:
            step_aside(other)


def come_back(user_id: int) -> Player | None:
    """Everything else was closed: lazer goes back on the list with what it was doing."""
    return _aside.pop(user_id, None)


def drop(user_id: int) -> None:
    player = _aside.pop(user_id, None)
    if player is None:
        return
    if player.match is not None:
        player.leave_match()
    if player.spectating is not None:
        player.spectating.remove_spectator(player)


def tidy(online: set[int]) -> None:
    """Forget sessions of closed clients and those which are not needed any more."""
    for user_id, player in list(_aside.items()):
        idle = player.match is None and player.spectating is None and (
            time.time() - player.login_time > 30  # may be just joining a room
        )
        if user_id not in online or idle:
            drop(user_id)


def on_silence(user_id: int, silence_end: int) -> None:
    player = _aside.get(user_id)
    if player is not None:
        player.silence_end = silence_end
        if player.match is not None:
            player.leave_match()
