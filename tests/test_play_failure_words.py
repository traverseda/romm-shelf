"""A launch that cannot start says why, and says what to do next (#40ba97e).

Both cases come from the Deck: a game RomM lists but nothing on disk matches it, and a squashfs
game whose mount helper isn't installed. Neither may reach the user as an empty failure.
"""

from pathlib import Path

import pytest
import typer

from romm_shelf import cli, player
from romm_shelf.library import LocalRom
from tests.conftest import rom


class Answers:
    """A RomM client that knows one ROM."""

    def __init__(self, one):
        self.one = one

    def rom_details(self, rom_id):
        return self.one.model_dump()


def test_a_game_not_installed_here_says_how_to_get_it(monkeypatch, settings, layout):
    absent = rom(900, "nes", "Never Downloaded.zip")
    monkeypatch.setattr(cli, "_context", lambda: (settings, object(), Answers(absent), layout))
    with pytest.raises(typer.BadParameter) as raised:
        cli._installed(900)
    assert "romm-shelf get 900" in str(raised.value.message)
    assert str(layout.roms) in str(raised.value.message)  # where it looked


def test_a_missing_helper_names_the_pack_that_has_it(monkeypatch, settings, layout):
    def no_tool(*_args):
        raise FileNotFoundError("squashfuse_ll isn't on PATH; `romm-shelf packs install tools` provides it")

    monkeypatch.setattr(player, "run_plan", no_tool)
    with pytest.raises(typer.BadParameter) as raised:
        cli._run_plan(settings, layout, LocalRom("linux", Path("Breath of the Wild (Recomp).squashfs")))
    assert "packs install tools" in str(raised.value.message)
