from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.objects.player import Action
from app.usecases import lazer_presence


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(lazer_presence.time, "monotonic", lambda: now.value)
    monkeypatch.setattr(lazer_presence, "_last_activity", {})
    return now


def make_player(action: Action) -> SimpleNamespace:
    player = SimpleNamespace(id=5, status=SimpleNamespace(action=action), updates=0)

    def update() -> None:
        player.updates += 1

    player.update_latest_activity_soon = update
    return player


def test_long_play_is_activity_once_a_minute(clock: SimpleNamespace) -> None:
    player = make_player(Action.Playing)
    lazer_presence._note_activity(player, True)
    for _ in range(12):  # two minutes, a sync every ten seconds
        clock.value += 10
        lazer_presence._note_activity(player, False)
    assert player.updates == 3


def test_open_client_is_not_activity(clock: SimpleNamespace) -> None:
    player = make_player(Action.Idle)
    lazer_presence._note_activity(player, True)  # just finished a play
    clock.value += 3600
    lazer_presence._note_activity(player, False)
    assert player.updates == 1

    player.status.action = Action.Afk
    lazer_presence._note_activity(player, True)
    assert player.updates == 1


async def test_login_is_noted_once_for_a_short_break(
    clock: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = []

    async def create(**login: object) -> None:
        saved.append((login["user_id"], login["ip"], login["osu_stream"]))

    monkeypatch.setattr(lazer_presence.logins_repo, "create", create)
    monkeypatch.setattr(lazer_presence, "_left", {})

    await lazer_presence._note_login(5, "192.0.2.1")
    lazer_presence._left[5] = clock.value
    clock.value += 60
    await lazer_presence._note_login(5, "192.0.2.1")
    assert saved == [(5, "192.0.2.1", "lazer")]

    clock.value += lazer_presence.RECONNECT_TIME
    await lazer_presence._note_login(5, "192.0.2.1")
    assert len(saved) == 2
