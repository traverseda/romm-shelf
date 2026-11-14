"""One copy of a game at a time: Steam can start a shortcut twice, and the second copy runs unseen."""

import os
import subprocess
import sys

import pytest

from romm_shelf import native


def test_a_second_hold_of_the_same_game_is_refused(tmp_path):
    lock = tmp_path / "run/play-900.lock"
    fd = native.hold(lock)
    try:
        with pytest.raises(native.AlreadyRunning):
            native.hold(lock)
    finally:
        os.close(fd)
    os.close(native.hold(lock))  # free again once the holder has gone


def test_another_game_is_not_held(tmp_path):
    fd = native.hold(tmp_path / "play-900.lock")
    try:
        os.close(native.hold(tmp_path / "play-1006.lock"))
    finally:
        os.close(fd)


def test_the_game_keeps_the_lock_after_play_is_gone(tmp_path):
    lock = tmp_path / "play-900.lock"
    fd = native.hold(lock)
    # The emulator inherits the lock; `play` (this process) then lets go of its own copy.
    game = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                            stdin=subprocess.PIPE, pass_fds=(fd,))
    os.close(fd)
    try:
        with pytest.raises(native.AlreadyRunning):
            native.hold(lock)
    finally:
        game.communicate(b"")
    os.close(native.hold(lock))


def test_play_refuses_a_game_that_is_already_running(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from romm_shelf import cli

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    fd = native.hold(tmp_path / "romm-shelf/play-900.lock")
    try:
        result = CliRunner().invoke(cli.app, ["play", "900"])
    finally:
        os.close(fd)
    assert result.exit_code == 1
    assert not (tmp_path / "data/romm-shelf/logs/play-900.log").exists()  # the running game's log is kept
