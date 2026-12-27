"""Multiplayer rooms of stable with players of lazer in them.

A room is always a `Match` of bancho. A player of lazer sits in a slot like anybody else and
does things through the same packets as stable, so commands, referees, history and limits
work for them too. The gateway (tsg-lazer) turns the state of the room, sent here after
every change, into what the lazer client understands.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING
from typing import Any

import app.packets
import app.settings
import app.state
from app.constants.mods import SPEED_CHANGING_MODS
from app.constants.mods import Mods
from app.constants.privileges import Privileges
from app.objects.beatmap import Beatmap
from app.objects.match import MatchTeams
from app.objects.match import MatchTeamTypes
from app.objects.match import MatchWinConditions
from app.objects.match import SlotStatus
from app.usecases import lazer_chat
from app.usecases import lazer_sessions

if TYPE_CHECKING:
    from app.objects.channel import Channel
    from app.objects.match import Match
    from app.objects.match import Slot
    from app.objects.player import Player

TAG = (MatchTeamTypes.tag_coop, MatchTeamTypes.tag_team_vs)
_PLAYING = (SlotStatus.playing, SlotStatus.complete)
_revision = int(time.time() * 1000)  # goes on also over a restart


class Refused(Exception):
    """Shown to the player as it is."""


# --- what the gateway is told ---------------------------------------------


def number(match: Match) -> int:
    """The same as in the address of the match on the website."""
    return match.web_id or 90_000_000 + match.seq_id


def describe(match: Match) -> dict[str, Any]:
    global _revision
    _revision += 1
    return {
        "revision": _revision, "number": number(match), "name": match.name,
        "password": match.passwd, "host": max(match.host_id, 0), "creator": match.creator_id,
        # while the host is choosing the next map the one from before stays on the screen
        "choosing": match.map_id <= 0,
        "map_id": match.map_id if match.map_id > 0 else max(match.prev_map_id, 0),
        "mode": match.mode.as_vanilla, "mods": int(match.mods), "freemods": match.freemods,
        "teams": int(match.team_type), "condition": int(match.win_condition),
        "in_progress": match.in_progress, "locked": match.locked,
        # with these the gateway knows a finished game from a stopped one
        "finished": match.games_finished, "results": match.last_results,
        "skip": match._skip_sent,
        "slots": [
            {
                "status": int(slot.status), "user_id": slot.player.id if slot.player else 0,
                "lazer": bool(slot.player and slot.player.lazer), "team": int(slot.team),
                "mods": int(slot.mods), "loaded": slot.loaded, "skipped": slot.skipped,
            }
            for slot in match.slots
        ],
    }


def everything() -> list[dict[str, Any]]:
    return [describe(match) for match in app.state.sessions.matches if match is not None]


def on_change(match: Match) -> None:
    lazer_chat.report({"room": describe(match)})


def on_gone(match: Match) -> None:
    lazer_chat.report({"room_gone": number(match)})


def results_of(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the results screen in lazer needs of a finished game."""
    return [
        {
            "user_id": r["player"].id, "team": int(r["team"]),
            **{key: r[key] for key in (
                "score", "max_combo", "n300", "n100", "n50", "ngeki", "nkatu", "nmiss", "acc",
                "mods", "passed", "grade",
            )},
        }
        for r in results
    ]


def has_lazer(match: Match) -> bool:
    return any(slot.player is not None and slot.player.lazer for slot in match.slots)


def on_frame(match: Match, slot: Slot, frame: dict[str, Any]) -> None:
    """How the play of somebody in stable is going, for the leaderboard in lazer."""
    if slot.player is not None and not slot.player.lazer and has_lazer(match):
        lazer_chat.report({
            "room_frame": number(match), "user_id": slot.player.id, "mode": match.mode.as_vanilla,
            "frame": frame,
        })


def on_invite(player: Player, target: Player) -> None:
    if (target.lazer or lazer_chat.is_here(target.id)) and player.match is not None:
        lazer_chat.report({
            "room_invite": number(player.match), "user_id": target.id, "by": player.id,
            "password": player.match.passwd,
        })


def invite_only_lazer(user_id: int, target_id: int, name: str) -> dict[str, Any]:
    """
    A room only for lazer is known just to the gateway, and nobody comes there from stable.
    BanchoBot tells that to the invited player; returned is what it says in the room.
    """
    player, target = lazer_chat._session(user_id), lazer_chat._session(target_id)
    if player is None:
        raise Refused("You are not connected to TSG yet, try again in a moment.")
    if target is None or target.is_bot_client:
        raise Refused("This player is not online.")
    if player.id in target.blocks or (target.pm_private and player.id not in target.friends):
        raise Refused(f"{target.name} does not accept invites from you.")
    name = " ".join(name.translate(str.maketrans("[]", "()")).split())
    target.send_bot(
        f"{player.name} invites you to the multiplayer room \"{name}\", but this room is only for "
        f"TSG Lazer, so you can't join it from stable. "
        f"[https://osu.{app.settings.DOMAIN}/docs/lazer How to get TSG Lazer]",
    )
    return lazer_chat.bot_message(
        f"{target.name} is not in TSG Lazer and this room is only for TSG Lazer, so they can't join "
        f"it from stable. I have told them. To play together make a new room and choose "
        f"\"Stable and lazer\" in \"Who can join\".",
    )


def on_message(channel: Channel, message: dict[str, Any], only: set[int] | None) -> None:
    match = next((m for m in app.state.sessions.matches if m is not None and m.chat is channel), None)
    if match is None:
        return
    listeners = [
        player.id for player in channel.players
        if player.lazer and (only is None or player.id in only)
        and message["sender"]["id"] not in player.blocks
    ]
    if listeners:
        lazer_chat.report({"room_message": number(match), "message": message, "users": listeners})


# --- what lazer can't play ------------------------------------------------


def unsupported(team_type: int, condition: int) -> str:
    """Why a room like this is not for lazer, empty when it is."""
    if team_type in TAG:
        return "Tag rooms can be played only in stable."
    if condition != MatchWinConditions.score:
        return "Only rooms played for the score can be shared with lazer."
    return ""


def keeps_out(match: Match, team_type: int, condition: int) -> bool:
    """Whether players of lazer in the room stand in the way of such settings; the room is told."""
    if not has_lazer(match) or not unsupported(team_type, condition):
        return False
    match.chat.send_bot(
        "There are players of TSG Lazer in the room. With them it can be only "
        "Head To Head or Team VS, played for the score.",
    )
    return True


# --- what players of lazer do ---------------------------------------------


async def _player(user_id: int) -> Player:
    """The session of lazer, made now when the player has also stable or the website chat open."""
    session = lazer_chat._session(user_id)
    if session is None:
        raise Refused("You are not connected to TSG yet, try again in a moment.")
    if not session.lazer and session.match is not None and session.match.get_slot(session) is not None:
        raise Refused("You are in a room on stable, leave it first.")
    player = await lazer_sessions.get_or_create(user_id)
    if player is None:
        raise Refused("Multiplayer is not available while restricted.")
    return player


def _inside(user_id: int) -> tuple[Player, Match, Slot]:
    player = lazer_sessions.get(user_id)
    match = player.match if player is not None else None
    slot = match.get_slot(player) if match is not None and player is not None else None
    if player is None or match is None or slot is None:
        raise Refused("You are not in this room any more.")
    return player, match, slot


def _only_host(player: Player, match: Match) -> None:
    if match.host is not player:
        raise Refused("Only the host of the room can do that.")


def _may_play(player: Player) -> None:
    if player.restricted:
        raise Refused("Multiplayer is not available while restricted.")
    if player.silenced:
        raise Refused("Multiplayer is not available while silenced.")


async def _packet(name: str, player: Player, **fields: Any) -> None:
    from app.api.domains import cho

    handler = getattr(cho, name)
    packet = handler.__new__(handler)
    for field, value in fields.items():
        setattr(packet, field, value)
    await packet.handle(player)


async def join(user_id: int, room: int, password: str) -> dict[str, Any]:
    player = await _player(user_id)
    match = next(
        (m for m in app.state.sessions.matches if m is not None and number(m) == room), None,
    )
    if match is None:
        raise Refused("This room does not exist any more.")
    if reason := unsupported(match.team_type, match.win_condition):
        raise Refused(reason)
    _may_play(player)
    if player.match is not None:
        player.leave_match()
    staff = bool(player.priv & Privileges.STAFF)
    if player.id in match.banned_ids and not staff:
        raise Refused("You are banned from this room.")
    if password != match.passwd and not staff and player.id not in (match.creator_id, match.host_id):
        raise Refused("Invalid password")  # the client knows this text
    if match.get_free() is None:
        raise Refused("The room is full.")
    await _packet("MatchJoin", player, match_id=match.id, match_passwd=password)
    if player.match is not match:
        raise Refused("The room could not be joined.")
    lazer_sessions.keep(player)
    return describe(match)


async def _map(map_id: int, md5: str, mode: int) -> Beatmap:
    bmap = await Beatmap.from_bid(map_id)
    if bmap is None or bmap.md5 != md5:
        raise Refused("This map is not on TSG.")
    if bmap.mode.as_vanilla not in (0, mode):
        raise Refused("This map can only be played in its own mode.")
    return bmap


async def create(
    user_id: int, name: str, password: str, map_id: int, md5: str, mode: int, mods: int,
    freemods: bool, teams: bool, size: int,
) -> dict[str, Any]:
    player = await _player(user_id)
    _may_play(player)
    bmap = await _map(map_id, md5, mode)
    if player.match is not None:
        player.leave_match()
    await _packet("MatchCreate", player, match_data=app.packets.MultiplayerMatch(
        name=name, passwd=password, map_name=bmap.full_name, map_id=bmap.id, map_md5=bmap.md5,
        slot_statuses=[SlotStatus.open] * size + [SlotStatus.locked] * (16 - size),
        host_id=player.id, mode=mode, mods=mods & SPEED_CHANGING_MODS if freemods else mods,
        team_type=MatchTeamTypes.team_vs if teams else MatchTeamTypes.head_to_head,
        freemods=freemods,
    ))
    if player.match is None:
        raise Refused("There are too many rooms right now.")
    lazer_sessions.keep(player)
    return describe(player.match)


def _resize(match: Match, size: int) -> None:
    """Opens or closes empty slots from the end, so that this many are left."""
    if size < sum(slot.player is not None for slot in match.slots):
        raise Refused("There are more players in the room than that.")
    left = size - sum(slot.status != SlotStatus.locked for slot in match.slots)
    wanted, new = (
        (SlotStatus.locked, SlotStatus.open) if left > 0 else (SlotStatus.open, SlotStatus.locked)
    )
    places = [slot for slot in match.slots if slot.status == wanted]
    for slot in places[:left] if left > 0 else places[left:] if left else []:
        slot.status = new


async def change(
    user_id: int, name: str | None = None, password: str | None = None, teams: bool | None = None,
    size: int | None = None, chosen: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Settings of the room, or the map and its mods (`chosen`)."""
    player, match, _ = _inside(user_id)
    _only_host(player, match)
    if match.in_progress:
        raise Refused("Settings can't be changed during a match.")
    if name is not None:
        match.name = name
    if password is not None:
        match.passwd = password
    if size is not None:
        _resize(match, size)
    team_type = MatchTeamTypes.team_vs if teams else MatchTeamTypes.head_to_head
    if teams is not None and team_type != match.team_type:
        if match.is_scrimming:
            raise Refused("Teams can't be changed during a scrim.")
        match.team_type = team_type
        occupied = [slot for slot in match.slots if slot.player is not None]
        for place, slot in enumerate(occupied):
            slot.team = MatchTeams(2 - place % 2) if teams else MatchTeams.neutral
    if chosen is not None:
        bmap = await _map(chosen["map_id"], chosen["md5"], chosen["mode"])
        if bmap.id != match.map_id:
            match.chat.send_bot(f"Selected: {bmap.embed}.")
        match.map_id, match.map_md5, match.map_name = bmap.id, bmap.md5, bmap.full_name
        match.mode = type(match.mode)(chosen["mode"])
        mods, freemods = Mods(chosen["mods"]), chosen["freemods"]
        if not freemods or not match.freemods:
            for slot in match.slots:
                slot.mods = Mods.NOMOD
        match.freemods = freemods
        match.mods = mods & SPEED_CHANGING_MODS if freemods else mods
        # who has the map is said again by every game
        match.unready_players()
    match.enqueue_state()
    return describe(match)


def _slot_of(match: Match, user_id: int) -> int:
    for place, slot in enumerate(match.slots):
        if slot.player is not None and slot.player.id == user_id:
            return place
    raise Refused("This player is not in the room.")


async def do(user_id: int, action: str, value: int = 0) -> dict[str, Any] | None:
    """One thing a player does in a room; returns how the room looks after it."""
    if action == "leave":
        player = lazer_sessions.get(user_id)
        if player is None or player.match is None:
            return None
        match = player.match
        await _packet("MatchPart", player)
        return describe(match) if match in app.state.sessions.matches else None

    player, match, slot = _inside(user_id)
    if action == "ready":
        if match.map_id <= 0:
            raise Refused("The host is choosing a map.")
        await _packet("MatchReady", player)
    elif action == "not_ready":
        await _packet("MatchNotReady", player)
    elif action == "no_map":
        await _packet("MatchNoBeatmap", player)
    elif action == "has_map":
        if slot.status == SlotStatus.no_map:
            await _packet("MatchHasBeatmap", player)
    elif action == "mods":
        if not match.freemods:
            raise Refused("Everybody plays with the same mods here.")
        # the speed belongs to the room; the packet of the host would change it
        speed = match.mods & SPEED_CHANGING_MODS
        await _packet("MatchChangeMods", player, mods=value & ~SPEED_CHANGING_MODS | speed)
    elif action == "slot":
        if not 0 <= value < 16 or match.slots[value].status != SlotStatus.open:
            raise Refused("This place is taken.")
        if match.in_progress:
            raise Refused("Places can't be changed during a match.")
        if match.locked and match.host is not player:
            raise Refused("The host locked the places.")
        await _packet("MatchChangeSlot", player, slot_id=value)
    elif action == "team":
        if match.locked and match.host is not player:
            raise Refused("The host locked the teams.")
        if match.in_progress:
            raise Refused("You can't change the team during a match.")
        if match.team_type == MatchTeamTypes.team_vs and slot.team != value:
            await _packet("MatchChangeTeam", player)
    elif action == "host":
        _only_host(player, match)
        await _packet("MatchTransferHost", player, slot_id=_slot_of(match, value))
    elif action == "kick":
        _only_host(player, match)
        target = match.slots[_slot_of(match, value)].player
        if target is None or target is player:
            raise Refused("You can't kick yourself.")
        target.leave_match()
        target.enqueue(app.packets.dispose_match(match.id))
    elif action == "lock":
        _only_host(player, match)
        match.locked = bool(value)
        match.enqueue_state(lobby=False)
    elif action == "invite":
        target = lazer_chat._session(value)
        if target is None:
            raise Refused("This player is not online.")
        if player.id in target.blocks or (target.pm_private and player.id not in target.friends):
            raise Refused(f"{target.name} does not accept invites from you.")
        await _packet("MatchInvite", player, user_id=value)
    elif action == "start":
        _only_host(player, match)
        if match.in_progress:
            raise Refused("The match has already started.")
        if match.map_id <= 0:
            raise Refused("The host is choosing a map.")
        if not any(s.status == SlotStatus.ready for s in match.slots):
            raise Refused("Nobody is ready.")
        await _packet("MatchStart", player)
    elif action == "abort":
        _only_host(player, match)
        if not match.in_progress:
            raise Refused("There is no match to stop.")
        match.abort()
    elif action == "loaded":
        if slot.status == SlotStatus.playing:
            await _packet("MatchLoadComplete", player)
    elif action == "skip":
        if slot.status == SlotStatus.playing and not slot.skipped:
            await _packet("MatchSkipRequest", player)
    elif action == "failed":
        if slot.status == SlotStatus.playing:
            await _packet("MatchFailed", player)
    elif action == "finished":
        await _packet("MatchComplete", player)
    elif action == "quit":
        # stable leaves the whole room, lazer goes back to it
        if slot.status in _PLAYING and match.in_progress:
            slot.status = SlotStatus.not_ready
            slot.last_score_frame = None
            match.enqueue_state(lobby=False)
            match.check_all_loaded()
            match.check_all_skipped()
            match.check_complete()
    else:
        raise Refused("TSG does not have that.")
    return describe(match) if player.match is match else None


async def frame(user_id: int, time: int, score: dict[str, int]) -> None:
    """How the play of somebody in lazer is going, for the leaderboard in stable."""
    player = lazer_sessions.get(user_id)
    if player is None or player.match is None:
        return
    await _packet("MatchScoreUpdate", player, play_data=app.packets.write_scoreframe(
        app.packets.ScoreFrame(
            time=time, id=0, num300=score["n300"], num100=score["n100"], num50=score["n50"],
            num_geki=score["ngeki"], num_katu=score["nkatu"], num_miss=score["nmiss"],
            total_score=score["total"], max_combo=score["max_combo"], current_combo=score["combo"],
            perfect=score["nmiss"] == 0 and score["combo"] == score["max_combo"],
            current_hp=score["hp"], tag_byte=0, score_v2=False,
        ),
    ))
