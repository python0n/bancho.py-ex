"""Maps uploaded from the editor of lazer.

The same sets, folders, owners and limits as for uploads from stable, only the
way in differs: the client first asks for ids, writes them into the .osu files
and then sends a plain .osz, or just the files which changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import app.state.services
from app.api.domains import osu as bss
from app.logging import Ansi
from app.logging import log
from app.objects.player import Player
from app.repositories import maps as maps_repo

MAX_DIFFICULTIES = 64
# ranked, approved, qualified and loved maps don't just disappear
KEPT_STATUSES = {2: "ranked", 3: "approved", 4: "qualified", 5: "loved"}

# one package is put in place at a time
_commit_lock = asyncio.Lock()


class UploadRefused(Exception):
    """Shown to the player as it is."""


async def reserve(
    player: Player, set_id: int | None, keep: list[int], create: int,
) -> dict[str, Any]:
    """Ids for a new set or for new difficulties of a set, and the files it has now."""
    if player.restricted:
        raise UploadRefused("Restricted players can't upload maps.")
    if not 1 <= len(set(keep)) + create <= MAX_DIFFICULTIES:
        raise UploadRefused(f"A set can have from 1 to {MAX_DIFFICULTIES} difficulties.")

    if set_id is None:
        if keep:
            raise UploadRefused("These difficulties belong to another set.")
        if await bss.bss_over_limit(player):
            raise UploadRefused(
                f"You already have {bss.BSS_MAX_SETS_PER_PLAYER} sets here, that's the limit.",
            )
        set_id = await bss._bss_reserve_set(player.id)
    else:
        await _check_access(player, set_id)
        if not set(keep) <= await _ids_of_set(set_id):
            raise UploadRefused(
                "The difficulties of this set have ids which TSG doesn't know. "
                "Download the set from TSG again and make the changes there.",
            )

    new_ids = await bss.bss_reserve_map_ids(set_id, create) if create else []
    log(f"[BSS] {player} prepares set {set_id} from lazer: keeps {keep}, new {new_ids}", Ansi.LCYAN)
    return {
        "set_id": set_id,
        "map_ids": [*keep, *new_ids],
        "files": await asyncio.to_thread(_files_of_set, bss.SUBMISSIONS_PATH / str(set_id)),
    }


async def upload(
    player: Player,
    set_id: int,
    archive: bytes | None,
    changed: list[tuple[str, bytes]],
    deleted: list[str],
) -> None:
    """A whole package, or changes to the one from before. All or nothing."""
    await _check_access(player, set_id)
    async with _commit_lock:
        folder = bss.SUBMISSIONS_PATH / str(set_id)
        fresh = bss.SUBMISSIONS_PATH / f".{set_id}.new"
        try:
            await asyncio.to_thread(_build, folder, fresh, archive, changed, deleted)
            found = await _check_maps(player, set_id, fresh)
            gone = await _removed_maps(set_id, set(found))
            await asyncio.to_thread(_put_in_place, folder, fresh)
        finally:
            await asyncio.to_thread(shutil.rmtree, fresh, True)

        await bss._bss_process_osu_files(
            [(name, content) for name, content in found.values()], set_id, player,
            ids={name: map_id for map_id, (name, _) in found.items()},
        )
        for map_id in gone:
            await maps_repo.delete_one(map_id)
            (bss.BEATMAPS_PATH / f"{map_id}.osu").unlink(missing_ok=True)

        await app.state.services.database.execute(
            "UPDATE bss_sets SET updated_at = NOW() WHERE set_id = :set_id", {"set_id": set_id},
        )
        bss._bss_evict_set_cache(set_id)

    log(
        f"[BSS] {player} uploaded set {set_id} from lazer: maps {sorted(found)}, removed {gone}",
        Ansi.LGREEN,
    )
    await app.state.services.redis.publish(
        "ex:bss_upload",
        json.dumps({"player_name": player.name, "set_id": set_id, "map_ids": sorted(found)}),
    )


async def _check_access(player: Player, set_id: int) -> None:
    error = await bss._bss_set_access_error(player, set_id)
    if error is None:
        return
    log(f"[BSS] {player} denied upload from lazer to set {set_id}: {error}", Ansi.LYELLOW)
    if error == "restricted":
        raise UploadRefused("Restricted players can't upload maps.")
    if set_id < bss.BSS_ID_OFFSET:
        raise UploadRefused(
            "This set comes from the official osu! website, so TSG can't change it. "
            "Only maps first uploaded to TSG can be updated here.",
        )
    raise UploadRefused("This set belongs to another player.")


async def _ids_of_set(set_id: int) -> set[int]:
    rows = await app.state.services.database.fetch_all(
        "SELECT id FROM maps WHERE set_id = :set_id "
        "UNION SELECT map_id FROM bss_map_ids WHERE set_id = :set_id",
        {"set_id": set_id},
    )
    return {int(row["id"]) for row in rows}


def _files_of_set(folder: Path) -> list[dict[str, str]]:
    if not folder.is_dir():
        return []
    files = []
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_file() and bss._bss_safe_relpath(name) == name:
            files.append({"name": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    # without the maps themselves there is nothing to build on, so the client sends everything
    return files if any(f["name"].lower().endswith(".osu") for f in files) else []


def _build(
    folder: Path, fresh: Path, archive: bytes | None,
    changed: list[tuple[str, bytes]], deleted: list[str],
) -> None:
    """The set as it is going to look, next to the one from before."""
    shutil.rmtree(fresh, ignore_errors=True)
    fresh.mkdir(parents=True)
    if archive is not None:
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as package:
                entries = [entry for entry in package.infolist() if not entry.is_dir()]
                if (
                    len(entries) > bss.BSS_MAX_FILES
                    or sum(entry.file_size for entry in entries) > bss.BSS_MAX_UNPACKED_BYTES
                ):
                    raise UploadRefused("This map has too many files or is too big.")
                for entry in entries:
                    if name := bss._bss_safe_relpath(entry.filename):
                        bss._bss_write_file(fresh, name, package.read(entry))
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as e:
            raise UploadRefused("The package could not be read.") from e
        return

    for file in _files_of_set(folder):
        target = fresh / file["name"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(folder / file["name"], target)
    for name in deleted:
        if safe := bss._bss_safe_relpath(name):
            (fresh / safe).unlink(missing_ok=True)
    for name, content in changed:
        if safe := bss._bss_safe_relpath(name):
            bss._bss_write_file(fresh, safe, content)
    files = [path for path in fresh.rglob("*") if path.is_file()]
    if (
        len(files) > bss.BSS_MAX_FILES
        or sum(path.stat().st_size for path in files) > bss.BSS_MAX_UNPACKED_BYTES
    ):
        raise UploadRefused("This map has too many files or is too big.")


def _put_in_place(folder: Path, fresh: Path) -> None:
    before = folder.with_name(f".{folder.name}.old")
    shutil.rmtree(before, ignore_errors=True)
    if folder.exists():
        folder.rename(before)
    fresh.rename(folder)
    shutil.rmtree(before, ignore_errors=True)


def _fields(content: bytes) -> dict[str, str]:
    """The first value of every "Key: value" line above the objects."""
    fields: dict[str, str] = {}
    for line in content.decode("utf-8-sig", errors="replace").splitlines():
        if line.startswith("[TimingPoints]") or line.startswith("[HitObjects]"):
            break
        key, separator, value = line.partition(":")
        if separator:
            fields.setdefault(key.strip(), value.strip())
    return fields


async def _check_maps(player: Player, set_id: int, fresh: Path) -> dict[int, tuple[str, bytes]]:
    """The difficulties of the package by id."""
    allowed = await _ids_of_set(set_id)
    found: dict[int, tuple[str, bytes]] = {}
    versions: set[str] = set()

    for path in sorted(fresh.rglob("*")):
        if path.suffix.lower() != ".osu" or not path.is_file():
            continue
        name = path.relative_to(fresh).as_posix()
        content = path.read_bytes()
        fields = _fields(content)
        version = fields.get("Version", "")

        map_id = int(fields.get("BeatmapID") or 0) if fields.get("BeatmapID", "").isdigit() else 0
        if map_id not in allowed or fields.get("BeatmapSetID") != str(set_id):
            raise UploadRefused(f"Difficulty \"{version}\" doesn't have the id it got from TSG.")
        if map_id in found:
            raise UploadRefused("Two difficulties have the same id.")
        if version.lower() in versions:
            raise UploadRefused(f"Two difficulties are called \"{version}\".")
        same = await maps_repo.fetch_one(md5=hashlib.md5(content).hexdigest())
        if same is not None and same["set_id"] != set_id:
            raise UploadRefused(f"Difficulty \"{version}\" is already a part of another set.")

        versions.add(version.lower())
        found[map_id] = (name, content)

    if not found:
        raise UploadRefused("There are no difficulties in this package.")
    if len(found) > MAX_DIFFICULTIES:
        raise UploadRefused(f"A set can have from 1 to {MAX_DIFFICULTIES} difficulties.")
    return found


async def _removed_maps(set_id: int, staying: set[int]) -> list[int]:
    gone = [row for row in await maps_repo.fetch_many(set_id=set_id) if row["id"] not in staying]
    for row in gone:
        if row["status"] in KEPT_STATUSES:
            raise UploadRefused(
                f"Difficulty \"{row['version']}\" is {KEPT_STATUSES[row['status']]}, "
                "so it can't be removed.",
            )
    return [row["id"] for row in gone]
