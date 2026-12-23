"""Music previews of sets uploaded to this server (BSS).

osu! makes them for its own sets only. A preview is cut from the song of the set
without decoding it: an mp3 is a row of independent frames.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

PREVIEW_MS = 10_000
# a song without a preview point starts at this part of it, as in the game
DEFAULT_START = 0.4
# an ogg can't be cut like this, so it is served whole, unless it is huge
MAX_WHOLE_BYTES = 20 * 1024 * 1024

# kbps of layer III: MPEG 1, and MPEG 2 / 2.5
_BITRATES = (
    (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
)
_SAMPLE_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def _frame(data: bytes, at: int) -> tuple[int, float] | None:
    """Size in bytes and length in ms of the layer III frame at `at`."""
    if at + 4 > len(data) or data[at] != 0xFF or data[at + 1] & 0xE0 != 0xE0:
        return None
    version, layer = data[at + 1] >> 3 & 3, data[at + 1] >> 1 & 3
    bitrate, rate = data[at + 2] >> 4, data[at + 2] >> 2 & 3
    if version == 1 or layer != 1 or bitrate in (0, 15) or rate == 3:
        return None
    first = version == 3
    hz = _SAMPLE_RATES[version][rate]
    kbps = _BITRATES[0 if first else 1][bitrate]
    size = (144 if first else 72) * kbps * 1000 // hz + (data[at + 2] >> 1 & 1)
    return size, (1152 if first else 576) * 1000 / hz


def cut_mp3(data: bytes, start_ms: int) -> bytes | None:
    """PREVIEW_MS of the song from `start_ms` (below 0: not set). None if it isn't an mp3."""
    at = 0
    if data[:3] == b"ID3" and len(data) > 10:
        at = 10 + (data[6] << 21 | data[7] << 14 | data[8] << 7 | data[9])

    frames: list[tuple[int, float]] = []  # where it is in the file, when it starts
    now = 0.0
    end = at
    while at + 4 <= len(data):
        found = _frame(data, at)
        # one matching header can be an accident, two in a row are a frame
        if found and (at + found[0] + 4 > len(data) or _frame(data, at + found[0])):
            size, length = found
            # the first frame can be a table of the whole file, without sound
            if frames or not any(tag in data[at : at + 200] for tag in (b"Xing", b"Info", b"VBRI")):
                frames.append((at, now))
                now += length
            at += size
            end = min(at, len(data))
        else:
            at = data.find(b"\xff", at + 1)
            if at < 0:
                break
    if len(frames) < 10:
        return None

    start = now * DEFAULT_START if start_ms < 0 else start_ms
    if start >= now:
        start = max(now - PREVIEW_MS, 0)
    first = next(i for i, (_, time) in enumerate(frames) if i == len(frames) - 1 or frames[i + 1][1] > start)
    last = next((offset for offset, time in frames[first:] if time >= start + PREVIEW_MS), end)
    return data[frames[first][0] : last]


def _song(osu_file: Path) -> tuple[str, int] | None:
    """Name of the audio file and the preview point from an .osu file."""
    name, start = "", -1
    for line in osu_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "AudioFilename":
            name = value.strip()
        elif key.strip() == "PreviewTime":
            try:
                start = int(float(value))
            except ValueError:
                pass
        elif line.startswith("[") and name:
            break
    return (name, start) if name else None


@lru_cache(maxsize=16)
def _build(audio: Path, changed: float, start_ms: int) -> bytes | None:
    data = audio.read_bytes()
    clip = cut_mp3(data, start_ms)
    if clip is None and len(data) <= MAX_WHOLE_BYTES:
        return data
    return clip


def bss_preview(osu_files: list[Path], set_dir: Path) -> bytes | None:
    """The preview of a set: of its first difficulty that has a song on disk."""
    root = set_dir.resolve()
    for osu_file in osu_files:
        song = _song(osu_file) if osu_file.is_file() else None
        if song is None:
            continue
        audio = (root / song[0].replace("\\", "/")).resolve()
        # the name comes from an uploaded file, so it must not lead outside of the set
        if audio.is_relative_to(root) and audio.suffix.lower() in (".mp3", ".ogg") and audio.is_file():
            return _build(audio, audio.stat().st_mtime, song[1])
    return None
