from __future__ import annotations

from app.usecases.duels import with_ghost


def test_only_an_offered_ghost_is_taken() -> None:
    story = {"wins": 2, "losses": 0, "ghosts": {"afk": 1}, "offered": ["afk", "farm", "sleep"]}
    assert with_ghost(story, "afk") == {"afk": 2}
    assert with_ghost(story, "farm") == {"afk": 1, "farm": 1}
    assert with_ghost(story, "retry") is None
