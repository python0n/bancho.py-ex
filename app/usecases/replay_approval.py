"""Saving a score that did not come from the stable client: a replay uploaded on
the website, after an admin accepted it in Shiina's admin panel (/ap/replays),
or a play sent by the lazer gateway.

The score goes through the same steps as a score sent from the game: mode with
Relax/Autopilot, accuracy, pp, best score status (pp best and score best),
the transactional insert that keeps one best score per map, the player's stats
(pp, accuracy, ranked score, grades, rank) and the in-game notifications.
"""

from __future__ import annotations

import asyncio
import json
import lzma
import struct
from datetime import datetime
from pathlib import Path
from typing import Any

import app.packets
import app.settings
import app.state
from app._typing import UNSET
from app.constants.clientflags import ClientFlags
from app.constants.gamemodes import GameMode
from app.constants.mods import Mods
from app.logging import Ansi
from app.logging import log
from app.objects.beatmap import Beatmap
from app.objects.beatmap import RankedStatus
from app.objects.beatmap import ensure_osu_file_is_available
from app.objects.score import Grade
from app.objects.score import Score
from app.objects.score import SubmissionStatus
from app.repositories import stats as stats_repo
from app.usecases.vanilla_scoring import commit_vanilla_score, DuplicateVanillaScore

REPLAYS_PATH = Path.cwd() / ".data/osr"
PENDING_PATH = REPLAYS_PATH / "pending"

# .osr timestamps are .NET ticks (100 ns since 0001-01-01)
_UNIX_EPOCH_TICKS = 621_355_968_000_000_000


class ApprovalError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


# decompressed replay frames: a 30 minute play is a few MB
MAX_REPLAY_FRAMES_SIZE = 16 * 1024 * 1024  # bytes


def _read_uleb128(data: bytes, pos: int) -> tuple[int, int]:
    # at most 5 bytes, as in the packet reader; the file comes from a user
    result = 0
    for shift in range(0, 35, 7):
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
    raise IndexError("string length is not a valid uleb128")


def _read_string(data: bytes, pos: int) -> int:
    """Skip an osu! string, return the position after it."""
    flag = data[pos]
    pos += 1
    if flag == 0x0B:
        length, pos = _read_uleb128(data, pos)
        pos += length
    return pos


def _read_osr(data: bytes) -> tuple[int, bytes]:
    """(time of the play in .NET ticks, compressed frames) from an .osr file."""
    pos = 1 + 4  # mode, version
    for _ in range(3):  # map md5, player name, replay md5
        pos = _read_string(data, pos)
    pos += 6 * 2 + 4 + 2 + 1 + 4  # hit counts, score, combo, perfect, mods
    pos = _read_string(data, pos)  # life bar
    ticks, length = struct.unpack_from("<qi", data, pos)
    pos += 12
    if not 0 <= length <= len(data) - pos:
        raise IndexError("the frames are cut short")
    return ticks, data[pos : pos + length]


def replay_frames(data: bytes) -> bytes:
    """The part of an .osr file kept on the server.

    The game and /v1/get_replay expect bare LZMA frames, the way the game sends
    them after a play; the header is built again for every download.
    """
    try:
        frames = _read_osr(data)[1]
    except (IndexError, struct.error):
        frames = b""
    if not frames.startswith(b"\x5d\x00\x00"):  # the LZMA header the game writes
        raise ApprovalError("invalid_replay", "The replay file is damaged.", 422)
    return frames


def parse_osr_times(data: bytes) -> tuple[datetime | None, int]:
    """(time the replay was played, length of the play in ms) from an .osr file."""
    try:
        ticks, compressed = _read_osr(data)
    except (IndexError, struct.error):
        return None, 0

    played_at: datetime | None = None
    try:
        # the client writes UTC ticks; the database keeps local server time like submit does
        played_at = datetime.fromtimestamp((ticks - _UNIX_EPOCH_TICKS) / 10_000_000)
        if played_at > datetime.now() or played_at.year < 2007:
            played_at = None
    except (OverflowError, OSError, ValueError):
        played_at = None

    length_ms = 0
    if compressed:
        try:
            # never decompress more than a real replay can hold (a small
            # file can otherwise unpack to gigabytes)
            decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
            frames = decompressor.decompress(
                compressed,
                max_length=MAX_REPLAY_FRAMES_SIZE,
            )
            if not decompressor.eof:
                raise ValueError("replay frames are over the size limit")
            for frame in frames.decode(errors="ignore").split(","):
                parts = frame.split("|")
                if len(parts) == 4 and parts[0] != "-12345":
                    w = int(parts[0])
                    if w > 0:
                        length_ms += w
        except Exception:
            length_ms = 0

    return played_at, length_ms


def _pending_file(osr_path: str) -> Path:
    """The pending .osr inside bancho's .data folder (Shiina stores its host path)."""
    return PENDING_PATH / Path(osr_path).name


async def approve_pending_replay(pending_id: int) -> dict[str, Any]:
    db = app.state.services.database

    row = await db.fetch_one(
        "SELECT * FROM pending_replays WHERE id = :id AND status = 0",
        {"id": pending_id},
    )
    if row is None:
        raise ApprovalError("not_found", "No pending replay with this id.", 404)

    player = await app.state.sessions.players.from_cache_or_sql(id=row["userid"])
    if player is None:
        raise ApprovalError("no_player", "The player does not exist.", 404)

    bmap = await Beatmap.from_md5(row["map_md5"])
    if bmap is None:
        raise ApprovalError("no_map", "The beatmap does not exist on the server.", 404)

    osr_file = _pending_file(row["osr_path"])
    if not osr_file.is_file():
        raise ApprovalError("no_replay", f"Replay file {osr_file.name} not found.", 404)
    osr_bytes = osr_file.read_bytes()
    # parsing can take a moment on a long replay: keep the server responsive
    played_at, length_ms = await asyncio.to_thread(parse_osr_times, osr_bytes)
    return await save_replay_score(
        player, bmap, dict(row), replay_frames(osr_bytes),
        played_at=played_at, length_ms=length_ms,
        pending_id=pending_id, osr_file=osr_file,
    )


async def save_replay_score(
    player: Any,
    bmap: Beatmap,
    row: dict[str, Any],
    osr_bytes: bytes | None,
    *,
    played_at: datetime | None,
    length_ms: int,
    pending_id: int | None = None,
    osr_file: Path | None = None,
    passed: bool = True,
    cheat: bool = False,
    unranked: bool = False,
    speed: float | None = None,
    lazer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save a score with its replay.

    An uploaded replay comes with `pending_id` and `osr_file`. Without them it
    is a play from lazer; only such a play may be a failed one (no replay then).

    `cheat` is a play with the cheat mods of the TSG client. It goes to
    rankings of its own and gives no medals, announcements or notifications.
    pp counts as if there were no cheats, only the usual mods matter.

    `unranked` is a play with mods of lazer that do not count: it is kept and
    counted as a play, but gives no pp and is never the best on a map.
    `speed` is set for DT and HT at another speed than 1.5x and 0.75x.
    `lazer` is what the Discord bot shows next to a play from lazer.
    """
    from app.api.domains.osu import _fmt_mods_for_announce
    from app.api.domains.osu import _is_ranked_for_first_places
    from app.api.domains.osu import pp_to_db
    from app.api.domains.osu import pp_to_float

    db = app.state.services.database
    from_lazer = pending_id is None
    if passed and not osr_bytes:
        raise ApprovalError("no_replay", "A passed play needs a replay.", 422)

    mods = Mods(int(row["mods"]))
    mode_vn = int(row["mode"])
    if mode_vn == 3:  # no relax/autopilot leaderboards in mania
        mode = GameMode(3)
    else:
        mode = GameMode.from_params(mode_vn, mods)
    if cheat:
        if mode not in (GameMode.VANILLA_OSU, GameMode.RELAX_OSU):
            raise ApprovalError("no_cheats", "No cheat ranking for these mods.", 422)
        mode = GameMode.CHEAT_RELAX_OSU if mods & Mods.RELAX else GameMode.CHEAT_OSU

    score = Score()
    score.bmap = bmap
    score.player = player
    score.mode = mode
    score.mods = mods
    score.score = int(row["score"])
    score.max_combo = int(row["max_combo"])
    score.n300 = int(row["n300"])
    score.n100 = int(row["n100"])
    score.n50 = int(row["n50"])
    score.nmiss = int(row["nmiss"])
    score.ngeki = int(row["ngeki"])
    score.nkatu = int(row["nkatu"])
    score.perfect = bool(row["perfect"])
    score.grade = Grade.from_str(row["grade"] or "N")
    score.passed = passed
    score.lazer = lazer
    score.client_checksum = row["replay_md5"]
    score.client_flags = ClientFlags(0)
    score.server_time = played_at or datetime.now()
    score.client_time = score.server_time
    score.time_elapsed = length_ms
    score.pp, score.sr = 0.0, 0.0
    score.status = SubmissionStatus.SUBMITTED if passed else SubmissionStatus.FAILED
    if passed and unranked:
        score.status = SubmissionStatus.UNRANKED

    # stats of an offline player are not in memory
    if mode not in player.stats:
        if cheat:  # most players never need this row, so it comes with the first play
            await db.execute(
                "INSERT IGNORE INTO stats (id, mode) VALUES (:id, :mode)",
                {"id": player.id, "mode": mode},
            )
        await player.stats_from_sql_full()

    async with app.state.score_submission_lock(score.client_checksum):
        if await db.fetch_one(
            "SELECT 1 FROM scores WHERE online_checksum = :checksum",
            {"checksum": score.client_checksum},
        ):
            raise ApprovalError("duplicate", "This score already exists on the server.", 409)

        score.acc = score.calculate_accuracy()

        if not unranked and await ensure_osu_file_is_available(bmap.id, expected_md5=bmap.md5):
            try:
                score.pp, score.sr = score.calculate_performance(bmap.id, clock_rate=speed)
            except Exception as e:
                log(f"[replay-approve] pp calc failed for map {bmap.id}: {e}", Ansi.LYELLOW)
                score.pp, score.sr = 0.0, 0.0
        score.pp = pp_to_float(score.pp)

        if score.passed and not unranked:
            await score.calculate_status()
        if score.passed and not unranked and bmap.status != RankedStatus.Pending:
            score.rank = await score.calculate_placement()

        # who holds #1 before this score is saved (for the bell of the player who loses it)
        previous_first = None
        if score.leaderboard_best and score.rank == 1 and not player.restricted and _is_ranked_for_first_places(bmap.status):
            from app.usecases.notifications import current_first_place
            previous_first = await current_first_place(bmap.md5, int(score.mode))

        params = {
            "map_md5": bmap.md5,
            "score": score.score,
            "pp": pp_to_db(score.pp),
            "acc": score.acc,
            "max_combo": score.max_combo,
            "mods": score.mods,
            "n300": score.n300,
            "n100": score.n100,
            "n50": score.n50,
            "nmiss": score.nmiss,
            "ngeki": score.ngeki,
            "nkatu": score.nkatu,
            "grade": score.grade.name,
            "status": score.status,
            "mode": score.mode,
            "play_time": score.server_time,
            "time_elapsed": score.time_elapsed,
            "client_flags": score.client_flags,
            "user_id": player.id,
            "perfect": score.perfect,
            "checksum": score.client_checksum,
        }
        insert_sql = (
            "INSERT INTO scores "
            "VALUES (NULL, "
            ":map_md5, :score, :pp, :acc, "
            ":max_combo, :mods, :n300, :n100, "
            ":n50, :nmiss, :ngeki, :nkatu, "
            ":grade, :status, :mode, :play_time, "
            ":time_elapsed, :client_flags, :user_id, :perfect, "
            ":checksum, 0, 0)"
        )
        keys = {"map_md5": bmap.md5, "user_id": player.id, "mode": score.mode}

        # Vanilla: durable independent snapshot BEFORE SQL COMMIT. The exact
        # staged filename and SHA-256 are linked in the same InnoDB transaction
        # as scores, stats and pending_replays approval. RX/AP unchanged.
        if score.mode < GameMode.RELAX_OSU:
            from app.usecases.vanilla_replay import stage_vanilla_replay
            from app.usecases.vanilla_replay_links_preview import (
                make_replay_intent, finalize_linked_replay,
            )
            _manual_staged = _manual_intent = None
            if score.passed:
                if len(osr_bytes) < 24:
                    raise ApprovalError("invalid_replay", "Approved replay is too short.", 422)
                _manual_staged = await asyncio.to_thread(stage_vanilla_replay, 
                    REPLAYS_PATH, score.client_checksum, osr_bytes,
                )
                _manual_intent = await asyncio.to_thread(make_replay_intent, 
                    _manual_staged, score.client_checksum, osr_bytes,
                )
            try:
                _vanilla_prev_stats = await commit_vanilla_score(
                    score, pending_id=pending_id, replay_intent=_manual_intent,
                    announce_global_rank=from_lazer,
                )
            except DuplicateVanillaScore as exc:
                # Known SQL duplicate: neither this score nor link was committed.
                if _manual_staged is not None:
                    await asyncio.to_thread(_manual_staged.discard)
                raise ApprovalError("duplicate", str(exc), 409) from exc
            # For other exceptions, SQL COMMIT might already have succeeded:
            # retain the durable stage for linked recovery. Do not discard.
        else:
            # RX/AP: preserve the existing approval transaction unchanged.
            async with db.transaction():
                await db.fetch_one(
                    "SELECT id FROM users WHERE id = :user_id FOR UPDATE",
                    {"user_id": player.id},
                )
                if score.status == SubmissionStatus.BEST:
                    await db.execute(
                        "UPDATE scores SET status = 1 "
                        "WHERE status IN (2, 3) AND map_md5 = :map_md5 "
                        "AND userid = :user_id AND mode = :mode",
                        keys,
                    )
                    old_score_best = await db.fetch_one(
                        "SELECT id, score FROM scores "
                        "WHERE map_md5 = :map_md5 AND userid = :user_id "
                        "AND mode = :mode AND status = 1 "
                        "ORDER BY score DESC LIMIT 1",
                        keys,
                    )
                    if old_score_best and old_score_best["score"] > score.score:
                        await db.execute(
                            "UPDATE scores SET status = 3 WHERE id = :id",
                            {"id": old_score_best["id"]},
                        )
                elif score.status == SubmissionStatus.SCORE_BEST:
                    await db.execute(
                        "UPDATE scores SET status = 1 "
                        "WHERE status = 3 AND map_md5 = :map_md5 "
                        "AND userid = :user_id AND mode = :mode",
                        keys,
                    )
                score.id = await db.execute(insert_sql, params)
                if pending_id is not None:
                    await db.execute(
                        "UPDATE pending_replays SET status = 1, reviewed_at = NOW(), "
                        "score_id = :score_id WHERE id = :id",
                        {"score_id": score.id, "id": pending_id},
                    )

    if not score.passed:
        pass  # no replay to keep, like after a failed play in stable
    elif score.mode < GameMode.RELAX_OSU:
        # COMMIT already succeeded; durable staged copy is recoverable by
        # vanilla_replay_links even if this process crashes right here.
        try:
            await asyncio.to_thread(finalize_linked_replay, _manual_staged, score.id, _manual_intent)
        except OSError as e:
            log(f"[replay-approve] linked replay {score.id} pending: {e}", Ansi.LRED)
        # Do NOT auto-delete the original Shiina file after COMMIT.
        # Shiina does not share Bancho's advisory flock: an external writer
        # can replace the pathname after an inode/hash check but before unlink.
        # The 54.9m read-only audit is the only permitted cleanup assessment.
    else:
        # RX/AP: preserve production publication behavior; separate risk remains.
        try:
            await asyncio.to_thread(
                (REPLAYS_PATH / f"{score.id}.osr").write_bytes, osr_bytes,
            )
            if osr_file is not None:
                osr_file.unlink()
        except OSError as e:
            log(f"[replay-approve] could not save the replay of {score.id}: {e}", Ansi.LRED)

    if score.mode < GameMode.RELAX_OSU:
        try:
            await app.state.services.redis.publish("ex:submit", score.toJSON())
        except Exception as exc:
            log(f"[vanilla-scoring] post-commit Redis publish failed: {exc}", Ansi.LRED)
    else:
        await app.state.services.redis.publish("ex:submit", score.toJSON())

    if score.mode < GameMode.RELAX_OSU:
        stats = player.stats[score.mode]
        prev_rank = _vanilla_prev_stats.rank
    else:
        """ Player stats, the same way as after an in-game submission """

        stats = player.stats[score.mode]
        prev_rank = stats.rank

        stats.playtime += score.time_elapsed // 1000
        stats.plays += 1
        stats.tscore += score.score
        stats.total_hits += score.n300 + score.n100 + score.n50
        if score.mode.as_vanilla in (1, 3):
            stats.total_hits += score.ngeki + score.nkatu

        updates: dict[str, Any] = {
            "plays": stats.plays,
            "playtime": stats.playtime,
            "tscore": stats.tscore,
            "total_hits": stats.total_hits,
        }

        if score.passed and not unranked and bmap.has_leaderboard:
            if score.max_combo > stats.max_combo:
                stats.max_combo = score.max_combo
                updates["max_combo"] = stats.max_combo

            if bmap.awards_ranked_pp and score.status == SubmissionStatus.BEST:
                additional_rscore = score.score
                if score.prev_best:
                    additional_rscore -= score.prev_best.score
                    if score.grade != score.prev_best.grade:
                        if score.grade >= Grade.A:
                            stats.grades[score.grade] += 1
                            updates[format(score.grade, "stats_column")] = stats.grades[score.grade]
                        if score.prev_best.grade >= Grade.A:
                            stats.grades[score.prev_best.grade] -= 1
                            updates[format(score.prev_best.grade, "stats_column")] = stats.grades[
                                score.prev_best.grade
                            ]
                elif score.grade >= Grade.A:
                    stats.grades[score.grade] += 1
                    updates[format(score.grade, "stats_column")] = stats.grades[score.grade]

                stats.rscore += additional_rscore
                updates["rscore"] = stats.rscore

                best_scores = await db.fetch_all(
                    "SELECT s.pp, s.acc FROM scores s "
                    "INNER JOIN maps m ON s.map_md5 = m.md5 "
                    "WHERE s.userid = :user_id AND s.mode = :mode "
                    "AND s.status = 2 AND m.status IN (2, 3) "
                    "ORDER BY s.pp DESC",
                    {"user_id": player.id, "mode": score.mode},
                )
                weighted_acc = sum(float(r["acc"]) * 0.95**i for i, r in enumerate(best_scores))
                bonus_acc = 100.0 / (20 * (1 - 0.95 ** len(best_scores)))
                stats.acc = (weighted_acc * bonus_acc) / 100
                updates["acc"] = stats.acc

                weighted_pp = sum(pp_to_float(r["pp"]) * 0.95**i for i, r in enumerate(best_scores))
                bonus_pp = 416.6667 * (1 - 0.9994 ** len(best_scores))
                stats.pp = round(weighted_pp + bonus_pp)
                updates["pp"] = stats.pp

                stats.rank = await player.update_rank(score.mode)

        await stats_repo.partial_update(
            player.id,
            score.mode.value,
            plays=updates.get("plays", UNSET),
            playtime=updates.get("playtime", UNSET),
            tscore=updates.get("tscore", UNSET),
            total_hits=updates.get("total_hits", UNSET),
            max_combo=updates.get("max_combo", UNSET),
            xh_count=updates.get("xh_count", UNSET),
            x_count=updates.get("x_count", UNSET),
            sh_count=updates.get("sh_count", UNSET),
            s_count=updates.get("s_count", UNSET),
            a_count=updates.get("a_count", UNSET),
            rscore=updates.get("rscore", UNSET),
            acc=updates.get("acc", UNSET),
            pp=updates.get("pp", UNSET),
        )

    """ Messages """

    performance = f"{score.pp:,.2f}pp"
    if bmap.status == RankedStatus.Loved and score.mode < GameMode.RELAX_OSU:
        performance = f"{score.score:,} score"

    if player.is_online and score.passed:
        text = f"Your replay on {bmap.full_name} was accepted"
        if from_lazer:
            text = f"Your lazer score on {bmap.full_name} was saved"
        if score.leaderboard_best and bmap.has_leaderboard and score.rank:
            text += f": #{score.rank} ({performance})"
        player.enqueue(app.packets.notification(text + "."))
        if not player.restricted:
            app.state.sessions.players.enqueue(app.packets.user_stats(player))

    if (
        score.leaderboard_best
        and bmap.has_leaderboard
        and score.rank == 1
        and not player.restricted
        and _is_ranked_for_first_places(bmap.status)
    ):
        announce_chan = app.state.sessions.channels.get_by_name("#announce")
        if announce_chan is not None:
            # the same words as for a play from stable: the Discord bot reads them
            by_score = score.mode < GameMode.RELAX_OSU and not performance.endswith("score")
            ann = [
                f"\x01ACTION achieved #1 on {bmap.embed}",
                f"with {f'{score.score:,} score, ' if by_score else ''}{score.acc:.2f}% for {performance}"
                f"{'' if from_lazer else ' (uploaded replay)'}.",
            ]
            if score.mods:
                ann.insert(1, f"+{_fmt_mods_for_announce(score.mods)}")
            if previous_first and previous_first["id"] != player.id:
                ann.append(
                    f"(Previous #1: [https://osu.{app.settings.DOMAIN}/u/"
                    f"{previous_first['id']} {previous_first['name']}])",
                )
            if cheat:
                # only on Discord: players of stable have no cheat rankings
                await app.state.services.redis.publish(
                    "ex:announce",
                    json.dumps({"player_name": player.name, "msg": " ".join(ann)}),
                )
            else:
                announce_chan.send(" ".join(ann), sender=player, to_self=True)

    from app.usecases.notifications import notify
    from app.usecases.notifications import notify_first_place_lost
    if not from_lazer:
        await notify(player.id, "replay_accepted", {"map": bmap.full_name, "pp": round(score.pp, 2)}, f"/scores/{score.id}")
    if not cheat:
        await notify_first_place_lost(previous_first, player.id, player.name, bmap)

    log(
        f"[replay-approve] {'lazer' if from_lazer else f'pending {pending_id}'} -> score {score.id} "
        f"({player.name}, {score.mode!r}, {score.pp:.2f}pp, status {score.status!r}, "
        f"rank {stats.rank} was {prev_rank})",
        Ansi.LGREEN,
    )

    return {
        "status": "success",
        "score_id": score.id,
        "pp": round(score.pp, 3),
        "acc": round(score.acc, 2),
        "mode": int(score.mode),
        "submission_status": int(score.status),
        "map_rank": score.rank,
        "player_rank": stats.rank,
        "medals": await _unlock_medals(score) if from_lazer and not cheat and not unranked else [],
    }


async def _unlock_medals(score: Score) -> list[dict[str, Any]]:
    """Medals for a play from lazer, on the same terms as for one from stable."""
    if not score.passed or not score.bmap.awards_ranked_pp or score.player.restricted:
        return []
    from app.usecases import achievements as achievements_usecases
    from app.usecases import user_achievements as user_achievements_usecases

    unlocked = []
    try:
        for medal in await achievements_usecases.fetch_user_locked(user_id=score.player.id):
            if medal["cond"](score, score.mode.as_vanilla):
                await user_achievements_usecases.create(score.player.id, medal["id"])
                unlocked.append({key: medal[key] for key in ("id", "file", "name", "desc")})
    except Exception as e:
        # the score is already saved, it must not look refused because of a medal
        log(f"[lazer] medals of score {score.id} failed: {e!r}", Ansi.LRED)
    return unlocked
