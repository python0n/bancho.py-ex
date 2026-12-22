from __future__ import annotations

import lzma
import struct

import pytest

from app.usecases.replay_approval import ApprovalError
from app.usecases.replay_approval import parse_osr_times
from app.usecases.replay_approval import replay_frames

FRAMES = lzma.compress(
    b"0|256|-500|0,-1|256|-500|0,1000|1|1|0,500|2|2|1,-12345|0|0|77",
    format=lzma.FORMAT_ALONE,
    filters=[{"id": lzma.FILTER_LZMA1, "dict_size": 1 << 21}],
)


def _osr(frames: bytes, declared: int | None = None) -> bytes:
    name = b"\x0b\x04" + b"name"
    return (
        struct.pack("<Bi", 0, 20260101) + name * 3
        + struct.pack("<hhhhhhihBi", 1, 0, 0, 0, 0, 0, 300, 1, 1, 0)
        + b"\x00" + struct.pack("<qi", 639_000_000_000_000_000, len(frames) if declared is None else declared)
        + frames + struct.pack("<q", 12)
    )


def test_only_the_frames_are_kept() -> None:
    assert replay_frames(_osr(FRAMES)) == FRAMES
    played_at, length = parse_osr_times(_osr(FRAMES))
    assert length == 1500 and played_at is not None


@pytest.mark.parametrize("data", [
    b"", b"\x00", FRAMES, _osr(b""), _osr(b"not frames"),
    _osr(FRAMES, declared=len(FRAMES) + 100), _osr(FRAMES, declared=-1), _osr(FRAMES)[:80],
])
def test_damaged_files_are_refused(data: bytes) -> None:
    with pytest.raises(ApprovalError):
        replay_frames(data)
