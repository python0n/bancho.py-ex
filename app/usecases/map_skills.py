"""What a map trains: votes of osu! players (user tags) and what can be read from the map itself.

`tools/map_skills.py` fills the table map_skills with it.
"""

from __future__ import annotations

from collections.abc import Collection

# a bit for each, in this order: only new ones at the end
SKILLS = ("jumps", "flow", "control", "streams", "speed", "bursts", "finger", "alt", "tech", "precision", "reading")
BITS = {skill: 1 << i for i, skill in enumerate(SKILLS)}

# names of the tags on osu.ppy.sh; a group stands for all of its tags
TAGS = {
    "jumps": "jumps",
    "skillset/jumps": "jumps",
    "streams/flow aim": "flow",
    "tech/aim control": "control",
    "skillset/streams": "streams",
    "streams/stamina": "streams",
    "streams/spaced streams": "streams",
    "streams/cutstreams": "streams",
    "streams/speed": "speed",
    "streams/bursts": "bursts",
    "streams/quads": "bursts",
    "tech/finger control": "finger",
    "skillset/alt": "alt",
    "skillset/tech": "tech",
    "tech/slider tech": "tech",
    "sliders/complex sv": "tech",
    "skillset/precision": "precision",
    "skillset/reading": "reading",
    "reading": "reading",
}
SMALL_CIRCLES = 5.5

# votes for nearly everything are a joke or say nothing, so such a map is not offered
MOST_TAGS = 26
MOST_SKILLS = 6

SLOWEST, FASTEST = 125.0, 40.0  # ms between notes at 1/4, so from 120 to 375 BPM
CLOSE = 110.0  # osu! px, farther notes are jumps
STREAM = 5
BURST = 3


def of_map(tags: Collection[str], style: str | None, cs: float) -> int:
    """Skills of a map as bits. `style` (jump, stream, burst, tech) counts when nobody voted."""
    skills = 0
    for tag in tags:
        skill = TAGS.get(tag) or TAGS.get(tag.split("/")[0])
        if skill is not None:
            skills |= BITS[skill]
    if len(tags) > MOST_TAGS or skills.bit_count() > MOST_SKILLS:
        skills = 0
    if not tags:
        skills |= BITS.get({"jump": "jumps", "stream": "streams", "burst": "bursts"}.get(style or "", ""), 0)
    if cs >= SMALL_CIRCLES:
        skills |= BITS["precision"]
    return skills


def fast_notes(osu: str) -> tuple[int, float]:
    """(BPM of the streams, part of the notes in them); bursts when there are hardly any streams."""
    notes: list[tuple[float, float, float]] = []
    inside = False
    for line in osu.splitlines():
        if line.startswith("["):
            inside = line.startswith("[HitObjects]")
        elif inside and line.strip():
            x, y, time, kind = line.split(",", 4)[:4]
            if not int(kind) & 8:
                notes.append((float(x), float(y), float(time)))
    if len(notes) < 2:
        return 0, 0.0

    runs: list[tuple[int, float]] = []  # notes, ms between them
    count, total = 1, 0.0
    for before, note in zip(notes, notes[1:]):
        gap = note[2] - before[2]
        near = (note[0] - before[0]) ** 2 + (note[1] - before[1]) ** 2 <= CLOSE**2
        fast = FASTEST <= gap <= SLOWEST and near
        if fast and (count == 1 or abs(gap - total / (count - 1)) <= 5):
            count, total = count + 1, total + gap
            continue
        if count >= BURST:
            runs.append((count, total / (count - 1)))
        count, total = (2, gap) if fast else (1, 0.0)
    if count >= BURST:
        runs.append((count, total / (count - 1)))

    long = [run for run in runs if run[0] >= STREAM]
    chosen = long if sum(n for n, _ in long) >= max(20, 0.05 * len(notes)) else runs
    if not chosen:
        return 0, 0.0
    chosen.sort(key=lambda run: run[1])
    all_notes, half = sum(n for n, _ in chosen), 0
    middle = chosen[-1][1]
    for n, gap in chosen:
        half += n
        if 2 * half >= all_notes:
            middle = gap
            break
    return round(15000 / middle), round(all_notes / len(notes), 3)
