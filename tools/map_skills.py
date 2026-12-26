#!/usr/bin/env python3.11
"""Fills map_skills: what every map trains (votes of osu! players), BPM of its streams, stars with mods.

Run from tools/. The votes are in online.db, the file every osu!(lazer) gets from ppy:
    python map_skills.py --tags /path/to/online.db [--files DIR ...] [--again]
Only maps with their .osu file in .data/osu or one of the other directories get stars with mods.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import databases
from akatsuki_pp_py import Beatmap
from akatsuki_pp_py import Calculator

sys.path.insert(0, os.path.abspath(os.pardir))
os.chdir(os.path.abspath(os.pardir))

import app.settings  # noqa: E402
from app.constants.mods import Mods  # noqa: E402
from app.usecases import map_skills  # noqa: E402

STARS = {
    "stars_ez": Mods.EASY,
    "stars_hr": Mods.HARDROCK,
    "stars_dt": Mods.DOUBLETIME,
    "stars_ezdt": Mods.EASY | Mods.DOUBLETIME,
    "stars_hrdt": Mods.HARDROCK | Mods.DOUBLETIME,
}


def votes(path: str) -> dict[int, set[str]]:
    tags: dict[int, set[str]] = defaultdict(set)
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as online:
        for map_id, name in online.execute("SELECT b.beatmap_id, t.name FROM beatmap_tags b JOIN tags t ON t.id = b.tag_id"):
            tags[map_id].add(name)
    return tags


def measure(content: bytes, stars: float) -> dict[str, float]:
    """Streams and stars with mods. The stars are scaled to those of osu!, the two calculators differ a bit."""
    beatmap = Beatmap(content=content.decode(errors="ignore"))
    plain = Calculator().difficulty(beatmap).stars
    bpm, share = map_skills.fast_notes(content.decode(errors="ignore"))
    out: dict[str, float] = {"stream_bpm": bpm, "stream_share": share}
    for column, mods in STARS.items():
        out[column] = round(Calculator(mods=int(mods)).difficulty(beatmap).stars * stars / max(plain, 0.1), 3)
    return out


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tags", required=True)
    parser.add_argument("--files", nargs="*", default=[])
    parser.add_argument("--again", action="store_true", help="also maps which did not change since the last time")
    args = parser.parse_args()

    folders = [Path(".data/osu"), *map(Path, args.files)]
    tags = votes(args.tags)
    columns = ["stream_bpm", "stream_share", *STARS]
    async with databases.Database(app.settings.DB_DSN) as database:
        styles = {
            row["map_id"]: row["style"] for row in await database.fetch_all("SELECT map_id, style FROM sh_map_style")
        }
        known = {
            row["map_id"]: (row["md5"], row["skills"]) for row in await database.fetch_all(
                "SELECT map_id, md5, skills FROM map_skills",
            )
        }
        maps = await database.fetch_all("SELECT id, md5, cs, diff FROM maps WHERE mode = 0 AND status IN (2, 3, 5) AND diff < 15")
        saved = broken = 0
        for row in maps:
            skills = map_skills.of_map(tags.get(row["id"], ()), styles.get(row["id"]), row["cs"])
            if known.get(row["id"]) == (row["md5"], skills) and not args.again:
                continue
            if not skills and row["id"] in known:
                await database.execute("UPDATE map_skills SET skills = 0 WHERE map_id = :map_id", {"map_id": row["id"]})
                continue
            file = next((path for folder in folders if (path := folder / f"{row['id']}.osu").is_file()), None)
            if file is None or not skills:
                continue
            content = file.read_bytes()
            if hashlib.md5(content).hexdigest() != row["md5"]:
                continue
            try:
                measured = measure(content, row["diff"])
            except Exception as e:  # noqa: BLE001 - one strange map must not stop the others
                broken += 1
                print(f"{row['id']}: {e}")
                continue
            await database.execute(
                f"REPLACE INTO map_skills (map_id, md5, skills, {', '.join(columns)}) "
                f"VALUES (:map_id, :md5, :skills, {', '.join(':' + c for c in columns)})",
                {"map_id": row["id"], "md5": row["md5"], "skills": skills, **measured},
            )
            saved += 1
    print(f"{saved} maps saved, {broken} could not be read, {len(known)} were known")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
