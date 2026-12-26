from __future__ import annotations

from app.usecases.duels import nerves_for
from app.usecases.duels import with_ghost


def test_only_an_offered_ghost_is_taken() -> None:
    story = {"wins": 2, "losses": 0, "ghosts": {"afk": 1}, "offered": ["afk", "farm", "sleep"]}
    assert with_ghost(story, "afk") == {"afk": 2}
    assert with_ghost(story, "farm") == {"afk": 1, "farm": 1}
    assert with_ghost(story, "retry") is None


def test_nerves() -> None:
    assert nerves_for(won=True, total=False, left=False, story_level=None) == 30
    assert nerves_for(won=True, total=True, left=False, story_level=3) == 50
    assert nerves_for(won=True, total=False, left=True, story_level=0) == 10
    assert nerves_for(won=False, total=True, left=False, story_level=2) == -10
    assert nerves_for(won=False, total=False, left=True, story_level=None) == -20
