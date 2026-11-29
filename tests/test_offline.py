"""An installed game runs with no RomM connection; its saves wait for the network."""

import httpx
import pytest
import typer

from romm_shelf import cli, library
from romm_shelf.library import match, scan_local
from romm_shelf.server import create_app


class Down:
    """A RomM client whose every call fails as if the network were gone."""

    def rom_details(self, rom_id):
        raise httpx.ConnectError("offline")


class Missing:
    """A RomM client that answers, saying the ROM isn't there."""

    def rom_details(self, rom_id):
        request = httpx.Request("GET", f"http://romm/api/roms/{rom_id}")
        raise httpx.HTTPStatusError("404", request=request, response=httpx.Response(404, request=request))


def _offline(monkeypatch, settings, layout, client):
    monkeypatch.setattr(cli, "_context", lambda: (settings, object(), client, layout))


def test_play_offline_uses_the_local_copy_from_the_launch_index(tmp_path, monkeypatch, settings, layout, remote):
    monkeypatch.setenv(library.CACHE_ENV, str(tmp_path))
    library.remember(match(scan_local(layout.roms), remote).matched)
    _offline(monkeypatch, settings, layout, Down())
    _, local, rom = cli._installed(1006)
    assert rom is None
    assert local.name == "Wizardry - The Knight of Diamonds.zip"
    assert local.path.is_file()


def test_play_offline_with_no_known_local_copy_says_so(tmp_path, monkeypatch, settings, layout):
    monkeypatch.setenv(library.CACHE_ENV, str(tmp_path))
    _offline(monkeypatch, settings, layout, Down())
    with pytest.raises(typer.BadParameter, match="no local copy is known"):
        cli._installed(1006)


def test_a_rom_romm_says_is_missing_is_not_launched_from_a_stale_index(
        tmp_path, monkeypatch, settings, layout, remote):
    monkeypatch.setenv(library.CACHE_ENV, str(tmp_path))
    library.remember(match(scan_local(layout.roms), remote).matched)
    _offline(monkeypatch, settings, layout, Missing())
    with pytest.raises(typer.BadParameter, match="no ROM 1006 in RomM"):
        cli._installed(1006)


def test_patches_still_apply_with_romm_down(monkeypatch, capsys):
    def offline():
        raise RuntimeError("RomM is down")

    monkeypatch.setattr(cli, "_context", offline)
    cli._refresh(None)  # the last mirrored copies stand; applying is local ansible-playbook
    assert "patches from RomM not refreshed" in capsys.readouterr().err


def _ui_with_romm_down(monkeypatch, settings):
    """The UI's server, with a library call that fails as if the wifi were out."""
    import json

    from fastapi.testclient import TestClient

    from romm_shelf import server

    def down(self, refresh: bool = False):
        raise httpx.ConnectError("no route to host")

    settings.credentials_path.write_text(
        json.dumps({"url": "http://127.0.0.1:9", "token": "t", "device_id": "d"}))
    monkeypatch.setattr(server.Shelf, "library", down)
    return TestClient(server.create_app(settings, ui=True, background=False))


def test_a_ui_view_that_needs_romm_says_why(monkeypatch, settings):
    """No wifi: the library view reports the cause rather than failing as a 500 (#4671773)."""
    answer = _ui_with_romm_down(monkeypatch, settings).get("/api/library")
    assert answer.status_code == 503
    assert "RomM is unreachable" in answer.json()["detail"]


def test_a_view_that_needs_nothing_still_answers_with_romm_down(monkeypatch, settings):
    """Activity is local, so the kiosk still has something to show offline."""
    assert _ui_with_romm_down(monkeypatch, settings).get("/api/activity").status_code == 200


def _ui_unreachable(settings):
    """The UI's server as it runs on the road: a credentials file naming a server nothing answers."""
    import json

    from fastapi.testclient import TestClient

    settings.credentials_path.write_text(
        json.dumps({"url": "http://127.0.0.1:9", "token": "t", "device_id": "d"}))
    return TestClient(create_app(settings, ui=True, background=False), raise_server_exceptions=False)


VIEWS = ["/api/library", "/api/rom/3001", "/api/rom/3001/slots", "/api/rom/3001/extras/cover",
         "/api/cover/3001", "/api/bios", "/api/sync-status", "/api/stamp", "/api/activity"]


def test_no_view_fails_as_a_500_when_romm_is_down(settings):
    """Every GET view answers from local state or names the reason; none crashes (#4671773).

    Audited by hand 2026-11-29: before 86c7ab2, /api/library and /api/rom/{id} raised
    httpx.ConnectError out of the route and came back 500 with no reason for the kiosk to show.
    """
    client = _ui_unreachable(settings)
    for path in VIEWS:
        answer = client.get(path)
        assert answer.status_code in (200, 503), f"{path}: {answer.status_code} {answer.text[:120]}"
        if answer.status_code == 503:
            assert "RomM is unreachable" in answer.json()["detail"], path


def test_the_sync_button_names_the_reason_when_romm_is_down(settings):
    """`Sync now` in the UI with no wifi: a stated reason, and no job left running (#4671773).

    Measured 2026-11-29: 503 in 0.02 s naming "RomM is unreachable". An earlier probe looked like
    a stuck job because it used this machine's real login (settings.credentials_path is not
    XDG-relative) and simply took ten seconds to fetch the library.
    """
    client = _ui_unreachable(settings)
    answer = client.post("/api/sync", json={})
    assert answer.status_code == 503
    assert "RomM is unreachable" in answer.json()["detail"]
    left_running = [j for j in client.get("/api/activity").json() if j["status"] == "running"]
    assert not left_running, left_running


def test_install_names_the_reason_when_romm_is_down(settings):
    """An install needs RomM: the answer says so instead of failing as a 500."""
    answer = _ui_unreachable(settings).post("/api/rom/3001/install", json={})
    assert answer.status_code == 503
    assert "RomM is unreachable" in answer.json()["detail"]
