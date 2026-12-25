from __future__ import annotations

import functools
from enum import IntEnum
from enum import unique

from app.constants.mods import Mods
from app.utils import escape_enum
from app.utils import pymysql_encode

GAMEMODE_REPR_LIST = (
    "vn!std",
    "vn!taiko",
    "vn!catch",
    "vn!mania",
    "rx!std",
    "rx!taiko",
    "rx!catch",
    "rx!mania",  # unused
    "ap!std",
    "ap!taiko",  # unused
    "ap!catch",  # unused
    "ap!mania",  # unused
)

# played in the TSG lazer client with its cheat mods, never in stable.
# not a part of the list above: commands and tools know nothing about them
CHEAT_REPR = {
    12: "ch!std",
    13: "ch!taiko",
    14: "ch!catch",
    15: "ch!mania",
    16: "chrx!std",
    17: "chrx!taiko",
    18: "chrx!catch",
}


@unique
@pymysql_encode(escape_enum)
class GameMode(IntEnum):
    VANILLA_OSU = 0
    VANILLA_TAIKO = 1
    VANILLA_CATCH = 2
    VANILLA_MANIA = 3

    RELAX_OSU = 4
    RELAX_TAIKO = 5
    RELAX_CATCH = 6
    RELAX_MANIA = 7  # unused

    AUTOPILOT_OSU = 8
    AUTOPILOT_TAIKO = 9  # unused
    AUTOPILOT_CATCH = 10  # unused
    AUTOPILOT_MANIA = 11  # unused

    CHEAT_OSU = 12
    CHEAT_TAIKO = 13
    CHEAT_CATCH = 14
    CHEAT_MANIA = 15
    # with the relax mod, pp like in rx!std and so on
    CHEAT_RELAX_OSU = 16
    CHEAT_RELAX_TAIKO = 17
    CHEAT_RELAX_CATCH = 18

    @classmethod
    def from_params(cls, mode_vn: int, mods: Mods) -> GameMode:
        mode = mode_vn

        if mods & Mods.AUTOPILOT:
            mode += 8
        elif mods & Mods.RELAX:
            mode += 4

        return cls(mode)

    @classmethod
    @functools.cache
    def valid_gamemodes(cls) -> list[GameMode]:
        ret = []
        for mode in cls:
            if mode not in (
                cls.RELAX_MANIA,
                cls.AUTOPILOT_TAIKO,
                cls.AUTOPILOT_CATCH,
                cls.AUTOPILOT_MANIA,
            ):
                ret.append(mode)
        return ret

    @property
    def as_vanilla(self) -> int:
        return self.value % 4

    @property
    def is_cheat(self) -> bool:
        return self.value >= 12

    def __repr__(self) -> str:
        return CHEAT_REPR.get(self.value) or GAMEMODE_REPR_LIST[self.value]
