"""A launch that cannot start says why, and says what to do next (#40ba97e).

Both cases come from the Deck: a game RomM lists but nothing on disk matches it, and a squashfs
game whose mount helper isn't installed. Neither may reach the user as an empty failure.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from romm_shelf import cli, player, server
from romm_shelf.library import LocalRom
from tests.conftest import rom


def no_tool(*_args):
    raise FileNotFoundError("squashfuse_ll isn't on PATH; `romm-shelf packs install tools` provides it")


def ui_app(monkeypatch, settings, local: dict | None = None):
    """The UI's app over a library that knows one packaged game."""
    import json

    from fastapi.testclient import TestClient

    settings.credentials_path.write_text(
        json.dumps({"url": "http://example.test", "token": "t", "device_id": "d"}))
    if local is None:
        local = {3001: LocalRom("linux", Path("Breath of the Wild (Recomp).squashfs"))}
    monkeypatch.setattr(server.Shelf, "library",
                        lambda self: SimpleNamespace(
                            roms={3001: rom(3001, "linux", "Breath of the Wild (Recomp).squashfs")},
                            local=local))
    return TestClient(server.create_app(settings, ui=True, background=False))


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
    """Measured 2026-11-29: the Deck's uv wheel raises exactly this, and no `tools` pack is
    published, so the remedy in the text may change under #d2fc1eb. What must not change is that
    the missing helper is named."""
    def no_tool(*_args):
        raise FileNotFoundError("squashfuse_ll isn't on PATH; `romm-shelf packs install tools` provides it")

    monkeypatch.setattr(player, "run_plan", no_tool)
    with pytest.raises(typer.BadParameter) as raised:
        cli._run_plan(settings, layout, LocalRom("linux", Path("Breath of the Wild (Recomp).squashfs")))
    assert "squashfuse_ll isn't on PATH" in str(raised.value.message)


def test_the_ui_gets_the_same_words_not_a_server_error(monkeypatch, settings):
    """The UI's Play button asks the route; a missing helper must come back as a reason (#d2fc1eb)."""
    monkeypatch.setattr(player, "run_plan", no_tool)
    answer = ui_app(monkeypatch, settings).post("/api/rom/3001/play")
    assert answer.status_code == 409
    assert "squashfuse_ll isn't on PATH" in answer.json()["detail"]


def test_the_ui_says_when_the_game_is_not_installed(monkeypatch, settings):
    """RomM lists the game; nothing here matches it. The route must not answer 202."""
    answer = ui_app(monkeypatch, settings, local={}).post("/api/rom/3001/play")
    assert answer.status_code == 409
    assert "not on this device" in answer.json()["detail"]


