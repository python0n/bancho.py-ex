from __future__ import annotations

from pathlib import Path

from app.usecases.map_preview import bss_preview
from app.usecases.map_preview import cut_mp3

# MPEG 1 layer III, 128 kbps, 44100 Hz: 417 bytes and 26.12 ms each
FRAME = b"\xff\xfb\x90\x00" + bytes(413)


def _song(seconds: int) -> bytes:
    return b"ID3\x04\x00\x00\x00\x00\x00\x0a" + bytes(10) + FRAME * int(seconds * 1000 / 26.1224)


def test_cuts_ten_seconds_on_whole_frames() -> None:
    clip = cut_mp3(_song(60), 30_000)
    assert clip is not None and clip[:4] == FRAME[:4]
    assert len(clip) % 417 == 0 and 9_900 < len(clip) / 417 * 26.1224 < 10_100


def test_preview_point_outside_of_the_song() -> None:
    assert cut_mp3(_song(60), -1) is not None
    clip = cut_mp3(_song(60), 999_999)
    assert clip is not None and 9_900 < len(clip) / 417 * 26.1224 < 10_100
    assert cut_mp3(_song(4), 0) == FRAME * int(4000 / 26.1224)


def test_not_an_mp3() -> None:
    assert cut_mp3(b"OggS" + bytes(5000), 0) is None
    assert cut_mp3(b"", 0) is None


def test_name_from_the_map_stays_inside_of_the_set(tmp_path: Path) -> None:
    folder = tmp_path / "set"
    folder.mkdir()
    (tmp_path / "secret.mp3").write_bytes(_song(20))
    (folder / "song.mp3").write_bytes(_song(20))
    osu = tmp_path / "1.osu"
    osu.write_text("[General]\nAudioFilename: ../secret.mp3\nPreviewTime: 0\n")
    assert bss_preview([osu], folder) is None
    osu.write_text("[General]\nAudioFilename: song.mp3\nPreviewTime: 5000\n")
    assert bss_preview([tmp_path / "missing.osu", osu], folder) is not None
