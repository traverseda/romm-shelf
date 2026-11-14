"""Steam's "Exit game" kills `play` before the game has saved: the push waits for the whole tree."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient

from romm_shelf import proctree, server
from romm_shelf.server import create_app

# The game: writes its state only after SIGTERM, half a second later, as RetroArch does on exit.
GAME = (
    "import signal, sys, time, pathlib\n"
    "def stop(*a):\n"
    "    time.sleep(0.5)\n"
    "    pathlib.Path(sys.argv[1]).write_text('state')\n"
    "    sys.exit(0)\n"
    "signal.signal(signal.SIGTERM, stop)\n"
    "print('ready', flush=True)\n"
    "while True: time.sleep(1)\n"
)
# `play`: starts the game as a grandchild (bwrap in between) and waits.
PLAY = (
    "import subprocess, sys\n"
    "wrapper = subprocess.Popen([sys.executable, '-c', 'import subprocess, sys; "
    "subprocess.Popen(sys.argv[1:]).wait()', sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
    "wrapper.wait()\n"
)


def _game_pid(play: int) -> int:
    for _ in range(100):
        for pid in proctree._children({play}).keys():
            if grandchildren := proctree._children({pid}):
                return next(iter(grandchildren))
        time.sleep(0.05)
    raise AssertionError("the game never started")


def test_wait_outlasts_a_killed_play_until_the_game_has_saved(tmp_path):
    state = tmp_path / "Game.state.auto"
    play = subprocess.Popen([sys.executable, "-c", PLAY, GAME, str(state)], stdout=subprocess.DEVNULL)
    try:
        game = _game_pid(play.pid)
        done = threading.Event()
        watcher = threading.Thread(target=lambda: (proctree.wait(play.pid, poll=0.05), done.set()))
        watcher.start()
        time.sleep(0.3)  # the watcher has seen the whole tree

        # Steam: SIGTERM to the game, while `play` and the wrapper die at once (SIGBUS, SIGKILL).
        os.kill(game, signal.SIGTERM)
        wrapper = proctree._stat(game)[0]
        os.kill(wrapper, signal.SIGKILL)
        play.kill()
        play.wait()

        assert not done.wait(0.2)  # `play` is gone, the game is still saving
        watcher.join(5)
        assert done.is_set()
        assert state.read_text() == "state"  # waited for the state, not just for `play`
    finally:
        play.kill()


def test_wait_returns_at_once_for_a_process_that_is_gone():
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    started = time.monotonic()
    proctree.wait(gone.pid)
    assert time.monotonic() - started < 1


def test_the_background_service_pushes_a_game_once_its_tree_exits(settings, monkeypatch):
    settings.credentials_path.write_text(
        json.dumps({"url": "http://example.test", "token": "t", "device_id": "d"}))
    synced = []
    waited = []
    monkeypatch.setattr(proctree, "wait", lambda pid: waited.append(pid))
    monkeypatch.setattr(server.Shelf, "sync", lambda self, ids, why, job=None: synced.append((ids, why)))
    client = TestClient(create_app(settings, watch_sleep=False))

    res = client.post("/api/hook/playing", params={"rom_id": 900, "pid": 4242})
    assert res.status_code == 202
    for _ in range(100):
        if synced:
            break
        time.sleep(0.01)
    assert waited == [4242]
    assert synced == [([900], "game-end")]
