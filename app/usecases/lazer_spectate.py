"""Watching plays live between stable and lazer.

A player of stable sends frames only when somebody watches, so a lazer player who
watches one is a spectator like any other. What the host sends goes to the gateway
(tsg-lazer) with everything else from `lazer_chat.events`. The other way, the
gateway gives frames of a lazer player as soon as somebody in stable watches.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

import app.packets
import app.state
from app.constants.gamemodes import GameMode
from app.constants.mods import Mods
from app.packets import ReplayAction
from app.packets import ReplayFrameBundle
from app.packets import ScoreFrame
from app.usecases import lazer_chat

if TYPE_CHECKING:
    from app.objects.player import Player

_FRAME = struct.Struct("<BBffi")
_ACTIONS = {
    "start": ReplayAction.NewSong, "play": ReplayAction.Standard, "passed": ReplayAction.Completion,
    "failed": ReplayAction.Fail, "quit": ReplayAction.SongSelect,
}


@dataclass
class _Play:
    sequence: int = 0
    told: bool = False  # that this play can't be watched


_plays: dict[int, _Play] = {}


# --- somebody in stable plays, somebody in lazer watches ------------------


def on_frames(host: Player, bundle: ReplayFrameBundle) -> None:
    """Called with everything a player of stable sends to spectators."""
    watchers = [player.id for player in host.spectators if player.lazer]
    if not watchers:
        return
    score = bundle.score_frame
    status = host.status
    lazer_chat.report({
        "play": {
            "host": host.id, "map_id": status.map_id, "mode": status.mode.as_vanilla,
            "mods": int(status.mods), "action": bundle.action.name,
            "frames": [[f.time, f.x, f.y, f.button_state] for f in bundle.replay_frames],
            "score": {
                "n300": score.num300, "n100": score.num100, "n50": score.num50,
                "ngeki": score.num_geki, "nkatu": score.num_katu, "nmiss": score.num_miss,
                "total": score.total_score, "combo": score.current_combo,
                "max_combo": score.max_combo,
            },
        },
        "watchers": watchers,
    })


async def watch(player: Player, host_id: int) -> None:
    """Make a lazer player watch `host_id` (0: nobody)."""
    from app.api.domains.cho import StartSpectating

    current = player.spectating
    host = app.state.sessions.players.get(id=host_id) if host_id else None
    if host is not None and (host.lazer or host.is_bot_client):
        host = None
    if current is host:
        return
    if current is not None:
        # also when the host logged in again: the old session is gone, but not for the spectator
        current.remove_spectator(player)
    if host is None:
        return
    packet = StartSpectating.__new__(StartSpectating)
    packet.target_id = host_id
    await packet.handle(player)


# --- somebody in lazer plays, somebody in stable watches ------------------


def watchers_of(host: Player) -> list[list[Any]]:
    return [[player.id, player.name] for player in host.spectators if not player.lazer]


def on_watchers(host: Player) -> None:
    """Called when the spectators of a player change."""
    if host.lazer:
        lazer_chat.report({"host": host.id, "stable_watchers": watchers_of(host)})


def pass_on(host: Player, play: dict[str, Any]) -> None:
    """Frames of a lazer player to everybody who watches from stable."""
    from app.objects.player import Action

    watchers = [player for player in host.spectators if not player.lazer]
    if not watchers:
        return
    state = _plays.setdefault(host.id, _Play())
    if play["action"] == "start":
        state.told = False
    if play["unsupported"]:
        if not state.told:
            state.told = True
            notice = app.packets.notification(
                f"{host.name} plays with something that is only in lazer ({play['unsupported']}), "
                "this play can't be watched from stable.",
            )
            for player in watchers:
                player.enqueue(notice)
        return

    status = host.status
    mods = Mods(play["mods"])
    if (status.map_id, status.mods, status.map_md5) != (play["map_id"], mods, play["map_md5"]):
        # the game of a spectator reads the map and mods from here
        status.map_id, status.mods, status.map_md5 = play["map_id"], mods, play["map_md5"]
        status.mode = GameMode(play["mode"])
        status.action = Action.Playing
        update = app.packets.user_stats(host)
        for player in watchers:
            player.enqueue(update)

    score = play["score"]
    frames = play["frames"]
    state.sequence = (state.sequence + 1) % 65536
    data = bytearray(struct.pack("<iH", 0, len(frames)))
    for time, x, y, buttons in frames:
        data += _FRAME.pack(buttons & 0xFF, 0, x, y, time)
    data.append(_ACTIONS[play["action"]])
    data += app.packets.write_scoreframe(ScoreFrame(
        time=frames[-1][0] if frames else 0, id=0,
        num300=score["n300"], num100=score["n100"], num50=score["n50"], num_geki=score["ngeki"],
        num_katu=score["nkatu"], num_miss=score["nmiss"], total_score=score["total"],
        max_combo=score["max_combo"], current_combo=score["combo"],
        perfect=score["nmiss"] == 0 and score["combo"] == score["max_combo"],
        current_hp=score["hp"], tag_byte=0, score_v2=False,
    ))
    data += struct.pack("<H", state.sequence)
    packet = app.packets.spectate_frames(bytes(data))
    for player in watchers:
        player.enqueue(packet)


def forget(online: set[int]) -> None:
    for user_id in _plays.keys() - online:
        del _plays[user_id]
