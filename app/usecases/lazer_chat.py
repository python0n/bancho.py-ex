"""Chat of lazer players, the same channels and private messages as in stable.

What players write in lazer goes through the same code as a message from stable
(commands, /np, limits, silences). The other way, `Channel` and `Player` report
every message here and the gateway (tsg-lazer) collects them with `events`.

In lazer a player has channels of their own, kept between logins and independent
of a game or website chat open at the same time.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

import app.packets
import app.settings
import app.state

if TYPE_CHECKING:
    from app.objects.channel import Channel
    from app.objects.player import Player

# numbers of channels as lazer knows them; public ones have their id from the database
PM_CHANNELS = 1_000_000_000  # + id of the other player
MESSAGE_LENGTH = 450
HISTORY = 100
HISTORY_TTL = 60 * 24 * 3600
# open only from the multiplayer screen of stable
HIDDEN_CHANNELS = {"#lobby", "#highlight", "#userlog"}

# the announcements of the server come without the closing \x01, stable shows them anyway
_ACTION = re.compile(r"^\x01ACTION (.*?)\x01?$", re.DOTALL)
_NOW_PLAYING = re.compile(
    rf"^is (?P<verb>\w+(?: to)?) \[https://osu\.{re.escape(app.settings.DOMAIN)}/b/(?P<id>\d+) (?P<title>.+)\]"
    r"(?: <(?P<ruleset>osu!\w*)>)?(?P<mods>(?: [+-]\w+)*)$",
)
_RULESETS = {"osu!taiko": " <Taiko>", "osu!catch": " <CatchTheBeat>", "osu!mania": " <osu!mania>"}
# mods the way stable writes them after /np
_NP_MODS = {
    "NF": "-NoFail", "EZ": "-Easy", "HD": "+Hidden", "HR": "+HardRock", "SD": "+SuddenDeath",
    "DT": "+DoubleTime", "NC": "+Nightcore", "HT": "-HalfTime", "FL": "+Flashlight",
    "SO": "-SpunOut", "PF": "+Perfect", "RX": "~Relax~", "AP": "~Autopilot~",
}

REFUSALS = {
    "silenced": "You are silenced.",
    "too fast": "You are sending messages too fast, slow down.",
    "no channel": "This channel does not exist.",
    "read only": "You can't write in this channel.",
    "blocked": "This player doesn't accept your messages.",
    "target silenced": "This player is silenced.",
    "no player": "This player does not exist.",
}


class MessageRefused(Exception):
    """Shown to the player as it is."""


@dataclass
class Chat:
    """The chat of one player who has lazer open."""

    user_id: int
    joined: set[str]  # names of public channels and "@<id>" for private ones
    since: float = field(default_factory=time.monotonic)


@dataclass
class _Sending:
    """The message a lazer player is sending right now, to recognise it on its way back."""

    user_id: int
    uuid: str
    message: dict[str, Any] | None = None


_sending: ContextVar[_Sending | None] = ContextVar("lazer_message", default=None)
_chats: dict[int, Chat] = {}

_events: deque[tuple[int, dict[str, Any]]] = deque(maxlen=2000)
_last_event = int(time.time() * 1000)  # goes on also over a restart
BOOT = _last_event  # another one means that rooms of stable are gone
_new_event = asyncio.Event()
_last_id = 0


def _next_id() -> int:
    """Numbers of messages: the time in milliseconds, never the same twice."""
    global _last_id
    _last_id = max(_last_id + 1, int(time.time() * 1000))
    return _last_id


# --- what happens in the chat ---------------------------------------------


def report(event: dict[str, Any]) -> None:
    """Anything the gateway should know at once."""
    global _last_event
    _last_event += 1
    _events.append((_last_event, event))
    _new_event.set()


def _message(message_id: int, sender: Player, text: str) -> dict[str, Any]:
    action = _ACTION.match(text)
    return {
        "id": message_id,
        "sender": {
            "id": sender.id, "name": sender.name, "priv": int(sender.priv),
            "country": sender.geoloc["country"]["acronym"],
        },
        "text": action[1] if action else text,
        "action": bool(action),
    }


def _recognise(message: dict[str, Any]) -> None:
    current = _sending.get()
    if current is not None and current.message is None and message["sender"]["id"] == current.user_id:
        message["uuid"] = current.uuid
        current.message = message


def _report(message: dict[str, Any], channels: dict[int, int]) -> None:
    """`channels`: who gets the message and in which channel."""
    _recognise(message)
    if channels:
        report({"message": message, "channels": channels})


def on_channel_message(
    channel: Channel, sender: Player, text: str, only: set[int] | None = None,
) -> int:
    """A message in a channel (`only`: seen just by them); returns its number."""
    message_id = _next_id()
    number = channel_id(channel)
    if number is None:
        if channel.real_name.startswith("#multi_"):
            from app.usecases import lazer_multi

            message = _message(message_id, sender, text)
            _recognise(message)
            lazer_multi.on_message(channel, message, only)
        return message_id
    listeners = {
        chat.user_id: number
        for chat in _chats.values()
        if channel.real_name in chat.joined and (only is None or chat.user_id in only)
        and not _blocks(chat.user_id, sender.id)
    }
    _report(_message(message_id, sender, text), listeners)
    return message_id


def on_private_message(target: Player, sender: Player, text: str) -> None:
    message = _message(_next_id(), sender, text)
    app.state.loop.create_task(_keep_private(target.id, message))
    listeners = {}
    for own, other in ((sender.id, target.id), (target.id, sender.id)):
        if (chat := _chats.get(own)) is not None:
            listeners[own] = PM_CHANNELS + other
            if f"@{other}" not in chat.joined:
                chat.joined.add(f"@{other}")
                app.state.loop.create_task(_save(chat))
    _report(message, listeners)


def on_silence(user_id: int) -> None:
    """Messages of a silenced player disappear, also in stable."""
    report({"silenced": user_id})


def _blocks(user_id: int, other_id: int) -> bool:
    player = _session(user_id)
    return player is not None and other_id in player.blocks


async def events(after: int, wait: float) -> dict[str, Any]:
    """What happened since `after`, waiting a while when there is nothing yet."""
    if after > _last_event or after <= 0:  # the gateway has just started
        return {"boot": BOOT, "last": _last_event, "events": []}
    if after == _last_event:
        _new_event.clear()
        try:
            await asyncio.wait_for(_new_event.wait(), wait)
        except asyncio.TimeoutError:
            pass
    return {
        "boot": BOOT, "last": _last_event,
        "events": [event for number, event in _events if number > after],
    }


# --- who is here ----------------------------------------------------------


def _session(user_id: int) -> Player | None:
    from app.api.ircserver.ircserver import main_session

    return main_session(user_id)


def is_here(user_id: int) -> bool:
    return user_id in _chats


async def _chat(user_id: int) -> Chat:
    chat = _chats.get(user_id)
    if chat is None:
        saved = await app.state.services.redis.get(f"lazer:chat:joined:{user_id}")
        joined = set(json.loads(saved)) if saved else {
            channel.real_name for channel in app.state.sessions.channels
            if channel.auto_join and not channel.instance
        }
        chat = _chats.setdefault(user_id, Chat(user_id, joined))
    return chat


async def _save(chat: Chat) -> None:
    await app.state.services.redis.set(
        f"lazer:chat:joined:{chat.user_id}", json.dumps(sorted(chat.joined)), ex=HISTORY_TTL,
    )


async def sync(online: set[int]) -> None:
    """Called with the list of players of lazer every few seconds."""
    for user_id in online - _chats.keys():
        await _chat(user_id)
    now = time.monotonic()
    for chat in list(_chats.values()):
        if chat.user_id not in online:
            if now - chat.since > 30:  # may be asking for channels before being on the list
                del _chats[chat.user_id]
            continue
        # being in the channels shows up in stable; other sessions have channels of their own
        player = _session(chat.user_id)
        if player is None or not player.lazer:
            continue
        for channel in list(app.state.sessions.channels):
            if channel.instance:
                continue
            if channel.real_name in chat.joined:
                player.join_channel(channel)
            else:
                player.leave_channel(channel, kick=False)


# --- channels -------------------------------------------------------------


def channel_id(channel: Channel) -> int | None:
    return None if channel.instance or channel.real_name in HIDDEN_CHANNELS else channel.id


def _by_id(player: Player, number: int) -> Channel | None:
    for channel in app.state.sessions.channels:
        if channel_id(channel) == number and channel.can_read(player.priv):
            return channel
    return None


def _describe(channel: Channel) -> dict[str, Any]:
    return {
        "id": channel_id(channel), "name": channel.real_name, "topic": channel.topic,
        "users": len(channel.players), "type": "PUBLIC",
    }


async def _player(user_id: int) -> Player | None:
    return _session(user_id) or await app.state.sessions.players.from_cache_or_sql(id=user_id)


async def _describe_private(other_id: int) -> dict[str, Any] | None:
    other = await _player(other_id)
    if other is None:
        return None
    return {
        "id": PM_CHANNELS + other.id, "name": other.name, "topic": "", "type": "PM",
        "with": other.id,
    }


async def channels(user_id: int) -> list[dict[str, Any]]:
    """Public channels a player may join."""
    player = await _player(user_id)
    if player is None:
        return []
    return [
        _describe(channel) for channel in app.state.sessions.channels
        if channel_id(channel) is not None and channel.can_read(player.priv)
    ]


async def _with_numbers(user_id: int, described: dict[str, Any], key: str) -> dict[str, Any]:
    redis = app.state.services.redis
    newest = await _entries(user_id, described["id"], 1)
    read = await redis.hget(f"lazer:chat:read:{user_id}", key)
    last = newest[-1]["id"] if newest else None
    if read is None and key.startswith("@") and newest and newest[-1]["from_id"] != user_id:
        read = 0  # somebody wrote for the first time
    if last and int(read or 0) < last and "with" in described and described["with"] != app.state.sessions.bot.id:
        from app.repositories import mail as mail_repo

        # may have been read on the website or in stable
        if not await mail_repo.is_unread(to_id=user_id, from_id=described["with"]):
            read = last
    # a public channel seen for the first time starts as read
    return {**described, "last": last, "read": last if read is None else int(read)}


async def joined(user_id: int) -> list[dict[str, Any]]:
    """Channels open in the game of a player."""
    player = await _player(user_id)
    if player is None:
        return []
    chat = await _chat(user_id)
    found = []
    for channel in app.state.sessions.channels:
        if (
            channel.real_name in chat.joined and channel_id(channel) is not None
            and channel.can_read(player.priv)
        ):
            found.append(await _with_numbers(user_id, _describe(channel), channel.real_name))
    for key in sorted(chat.joined):
        if key.startswith("@") and (private := await _describe_private(int(key[1:]))):
            found.append(await _with_numbers(user_id, private, key))
    return found


async def channel(user_id: int, number: int) -> dict[str, Any] | None:
    player = await _player(user_id)
    if player is None:
        return None
    if number > PM_CHANNELS:
        private = await _describe_private(number - PM_CHANNELS)
        return private and await _with_numbers(user_id, private, f"@{number - PM_CHANNELS}")
    found = _by_id(player, number)
    return found and await _with_numbers(user_id, _describe(found), found.real_name)


async def join(user_id: int, number: int) -> dict[str, Any] | None:
    described = await channel(user_id, number)
    if described is not None:
        chat = await _chat(user_id)
        chat.joined.add(f"@{described['with']}" if number > PM_CHANNELS else described["name"])
        await _save(chat)
    return described


async def leave(user_id: int, number: int) -> None:
    described = await channel(user_id, number)
    if described is not None:
        chat = await _chat(user_id)
        chat.joined.discard(f"@{described['with']}" if number > PM_CHANNELS else described["name"])
        await _save(chat)


async def mark_read(user_id: int, number: int, message_id: int) -> None:
    from app.repositories import mail as mail_repo

    described = await channel(user_id, number)
    if described is None:
        return
    private = number > PM_CHANNELS
    key = f"@{described['with']}" if private else described["name"]
    await app.state.services.redis.hset(f"lazer:chat:read:{user_id}", key, message_id)
    if private:  # stable does not have to show them again on the next login
        await mail_repo.mark_conversation_as_read(to_id=user_id, from_id=described["with"])


# --- history --------------------------------------------------------------


def _pair(one: int, other: int) -> str:
    return f"lazer:chat:private:{min(one, other)}:{max(one, other)}"


def _entry(message: dict[str, Any]) -> str:
    return json.dumps(
        {
            "id": message["id"], "from_id": message["sender"]["id"],
            "from": message["sender"]["name"], "text": message["text"], "action": message["action"],
        },
        ensure_ascii=False,
    )


async def _older_mail(one: int, other: int, before: float) -> list[str]:
    """Private messages from before there was any chat in lazer."""
    rows = await app.state.services.database.fetch_all(
        "SELECT m.id, m.from_id, m.msg, m.time, u.name FROM mail m JOIN users u ON u.id = m.from_id "
        "WHERE ((m.from_id = :one AND m.to_id = :other) OR (m.from_id = :other AND m.to_id = :one)) "
        "AND m.time < :before ORDER BY m.id DESC LIMIT :limit",
        {"one": one, "other": other, "before": int(before), "limit": HISTORY},
    )
    entries = []
    previous = 0
    for row in reversed(rows):
        previous = max(previous + 1, int(row["time"] or 0) * 1000)
        action = _ACTION.match(row["msg"])
        entries.append(_entry({
            "id": previous, "sender": {"id": row["from_id"], "name": row["name"]},
            "text": action[1] if action else row["msg"], "action": bool(action),
        }))
    return entries


async def _seed(one: int, other: int, before: float) -> None:
    redis = app.state.services.redis
    if not await redis.exists(_pair(one, other)):
        if entries := await _older_mail(one, other, before):
            await redis.rpush(_pair(one, other), *entries)


_private_lock = asyncio.Lock()


async def _keep_private(target_id: int, message: dict[str, Any]) -> None:
    key = _pair(target_id, message["sender"]["id"])
    redis = app.state.services.redis
    async with _private_lock:
        await _seed(target_id, message["sender"]["id"], message["id"] / 1000 - 1)
        await redis.rpush(key, _entry(message))
        await redis.ltrim(key, -HISTORY, -1)
        await redis.expire(key, HISTORY_TTL)

    if not is_here(target_id):
        # opens by itself the next time they play on lazer, if they ever did
        saved = await redis.get(f"lazer:chat:joined:{target_id}")
        if saved:
            joined = set(json.loads(saved)) | {f"@{message['sender']['id']}"}
            await _save(Chat(target_id, joined))


async def _entries(user_id: int, number: int, limit: int) -> list[dict[str, Any]]:
    """Newest messages of a channel, the oldest first."""
    redis = app.state.services.redis
    if number > PM_CHANNELS:
        other = number - PM_CHANNELS
        async with _private_lock:
            await _seed(user_id, other, time.time() - 1)
        return [json.loads(raw) for raw in await redis.lrange(_pair(user_id, other), -limit, -1)]

    found = next((c for c in app.state.sessions.channels if channel_id(c) == number), None)
    if found is None:
        return []
    entries = []
    for raw in reversed(await redis.lrange(f"chat:history:{found.real_name}", 0, limit - 1)):
        entry = json.loads(raw)
        action = _ACTION.match(entry["msg"])
        entries.append({
            # messages from before they had numbers
            "id": entry.get("id") or entry["time"] * 1000 + len(entries),
            "from_id": entry["from_id"], "from": entry["from"],
            "text": action[1] if action else entry["msg"], "action": bool(action),
        })
    return entries


async def messages(user_id: int, number: int, limit: int) -> list[dict[str, Any]] | None:
    """The last messages of a channel, None when the player may not read it."""
    player = await _player(user_id)
    if player is None or (number < PM_CHANNELS and _by_id(player, number) is None):
        return None
    entries = await _entries(user_id, number, limit)
    senders = {}
    for sender_id in {entry["from_id"] for entry in entries}:
        if (sender := await _player(sender_id)) is not None:
            senders[sender_id] = _message(0, sender, "")["sender"]
    return [
        {
            "id": entry["id"], "text": entry["text"], "action": entry["action"],
            "sender": senders.get(entry["from_id"])
            or {"id": entry["from_id"], "name": entry["from"], "priv": 0, "country": "xx"},
        }
        for entry in entries if entry["from_id"] not in player.blocks
    ]


# --- writing --------------------------------------------------------------


async def _like_stable(text: str) -> str:
    """/np of lazer in the words of stable, so the bot knows the map too."""
    from app.objects.beatmap import Beatmap

    playing = _NOW_PLAYING.match(text)
    if playing is None:
        return text
    bmap = await Beatmap.from_bid(int(playing["id"]))
    if bmap is None:
        return text
    mods = "".join(f" {_NP_MODS.get(mod[1:], mod)}" for mod in playing["mods"].split())
    return (
        f"is {playing['verb']} [https://osu.{app.settings.DOMAIN}/beatmapsets/{bmap.set_id}"
        f"#/{bmap.id} {playing['title']}]{_RULESETS.get(playing['ruleset'] or '', '')}{mods}"
    )


def bot_message(text: str) -> dict[str, Any]:
    """What BanchoBot says in a multiplayer room of lazer."""
    return _message(_next_id(), app.state.sessions.bot, text)


async def room_message(
    user_id: int, text: str, action: bool, uuid: str, match_id: int | None = None,
) -> dict[str, Any]:
    """A message for a multiplayer room of lazer: the same rules, but the gateway delivers it."""
    from app.api.domains.cho import chat_flood_limited

    player = _session(user_id)
    if player is None:
        raise MessageRefused("You are not connected to TSG yet, try again in a moment.")
    text = " ".join(text.split())
    if not text:
        raise MessageRefused("The message is empty.")
    if len(text) > MESSAGE_LENGTH:
        raise MessageRefused(f"Messages can have up to {MESSAGE_LENGTH} characters.")
    if player.silenced:
        raise MessageRefused(REFUSALS["silenced"])
    if chat_flood_limited(player):
        raise MessageRefused(REFUSALS["too fast"])
    if action:
        text = f"\x01ACTION {await _like_stable(text)}\x01"
    if match_id is not None:  # read only by the staff, like the chat of matches in stable
        from app.objects.channel import save_match_message

        await save_match_message(match_id, user_id, text, hidden=False)
    return {**_message(_next_id(), player, text), "uuid": uuid}


async def _checked(text: str, action: bool) -> str:
    text = " ".join(text.split())
    if not text:
        raise MessageRefused("The message is empty.")
    if len(text) > MESSAGE_LENGTH:
        raise MessageRefused(f"Messages can have up to {MESSAGE_LENGTH} characters.")
    return f"\x01ACTION {await _like_stable(text)}\x01" if action else text


async def send(user_id: int, number: int, text: str, action: bool, uuid: str) -> dict[str, Any]:
    """Send a message as a player; returns it, as everybody else sees it."""
    from app.api.domains.cho import SendMessage
    from app.api.domains.cho import SendPrivateMessage

    player = _session(user_id)
    if player is None:
        raise MessageRefused("You are not connected to TSG yet, try again in a moment.")
    text = await _checked(text, action)

    handler: type[SendMessage] | type[SendPrivateMessage]
    if number > PM_CHANNELS:
        target = await _player(number - PM_CHANNELS)
        if target is None:
            raise MessageRefused(REFUSALS["no player"])
        recipient, handler = target.name, SendPrivateMessage
    else:
        found = _by_id(player, number)
        if found is None:
            raise MessageRefused(REFUSALS["no channel"])
        player.join_channel(found)  # nothing happens when already there
        recipient, handler = found.real_name, SendMessage

    return {**await _write(player, handler, recipient, text, uuid), "channel": number}


async def _write(
    player: Player, handler: type[SendMessage] | type[SendPrivateMessage], recipient: str, text: str,
    uuid: str,
) -> dict[str, Any]:
    packet = handler.__new__(handler)
    packet.msg = app.packets.Message(player.name, text, recipient, player.id)
    current = _Sending(player.id, uuid)
    token = _sending.set(current)
    try:
        reason = await packet.handle(player)
    finally:
        _sending.reset(token)
    if current.message is None:
        raise MessageRefused(REFUSALS.get(reason or "", "The message could not be sent."))
    return current.message


async def send_to_match(user_id: int, text: str, action: bool, uuid: str) -> dict[str, Any]:
    """A message in the room of stable where the player is, also a command of the bot."""
    from app.api.domains.cho import SendMessage

    from app.usecases import lazer_sessions

    player = lazer_sessions.get(user_id)
    if player is None or player.match is None:
        raise MessageRefused("You are not in this room any more.")
    return await _write(player, SendMessage, "#multiplayer", await _checked(text, action), uuid)
