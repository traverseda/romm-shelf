"""`play` hands its saves to the game service (design.md § The game service)."""

from pathlib import Path

import pytest
import typer

from romm_shelf import cli, games
from romm_shelf.library import LocalRom

LOCAL = LocalRom("nes", Path("/roms/nes/Wizardry.zip"))


@pytest.fixture
def answer(monkeypatch):
    calls = []

    def set_answer(value):
        monkeypatch.setattr(games, "start", lambda path, pid: calls.append((path, pid)) or value)
        return calls
    return set_answer


@pytest.mark.parametrize("value", [(games.SYNCED, 1006), (games.OFFLINE, 1006), (games.UNMATCHED, 0), None])
def test_play_starts_the_game_whatever_the_service_says(answer, value):
    import os
    calls = answer(value)
    cli._start_game(LOCAL, 1006)  # returns: the game starts
    assert calls == [(str(LOCAL.path), os.getpid())]


def test_play_stops_a_second_copy(answer):
    answer((games.RUNNING, 1006))
    with pytest.raises(typer.Exit):
        cli._start_game(LOCAL, 1006)


def test_a_running_game_keeps_its_slot(monkeypatch, layout):
    from romm_shelf.service import SwitchFailed, switch_slot
    from tests.conftest import rom
    from types import SimpleNamespace
    monkeypatch.setattr(games, "running_rom_ids", lambda bus="SESSION": {1006})
    with pytest.raises(SwitchFailed, match="running"):
        switch_slot(SimpleNamespace(device_id="d"), None, layout, [], rom(1006, "nes", "Wizardry.zip"), "default")
