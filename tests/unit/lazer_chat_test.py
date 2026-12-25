from __future__ import annotations

import pytest

from app.usecases.lazer_chat import _ACTION


@pytest.mark.parametrize(
    ("message", "text"),
    [
        ("\x01ACTION is listening to [https://a b]\x01", "is listening to [https://a b]"),
        ("\x01ACTION achieved #1 on [https://a b] with 1 score.", "achieved #1 on [https://a b] with 1 score."),
        ("\x01ACTION one\ntwo\x01", "one\ntwo"),
        ("hello", None),
        ("ACTION hello", None),
    ],
)
def test_action(message: str, text: str | None) -> None:
    found = _ACTION.match(message)
    assert (found[1] if found else None) == text
