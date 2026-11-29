"""The game service (design.md § The game service): Start's answers, the push after the game exits,
and the D-Bus side against a private bus."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

import pytest

from tests.conftest import rom
from romm_shelf import games, library, proctree
from romm_shelf.execute import GateClosed
from romm_shelf.games import OFFLINE, RUNNING, SYNCED, UNMATCHED, GameService, InvalidPid, check_pid

RUNNING_ROM_IDS = games.running_rom_ids  # the real one: conftest stubs it for every test

GAME = rom(1006, "nes", "Wizardry - The Knight of Diamonds.zip")


@pytest.fixture
def spawn():
    """A stand-in game process; killed at the end of the test."""
    procs = []

    def start() -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        procs.append(p)
        return p

    yield start
    for p in procs:
        p.kill()
        p.wait()


class Calls:
    """resolve/pull/push for GameService, recording what happened."""

    def __init__(self, rom=GAME, pull_writes=True):
        self.rom, self.pull_writes = rom, pull_writes
        self.pulls, self.pushes, self.written = [], [], []
        self.release = threading.Event()  # set: the pull's fetches are done
        self.release.set()
        self.pushed = threading.Event()

    def resolve(self, path):
        if isinstance(self.rom, Exception):
            raise self.rom
        return self.rom

    def pull(self, rom, gate):
        self.pulls.append(rom.id)
        self.release.wait(5)
        if self.pull_writes:
            try:
                with gate.hold():
                    self.written.append(rom.id)
            except GateClosed:
                pass

    def push(self, rom):
        self.pushes.append(rom.id)
        self.pushed.set()

    def service(self, deadline=2.0):
        return GameService(self.resolve, self.pull, self.push, deadline=deadline, poll=0.05)


def _start(service, game, path="/roms/nes/Wizardry - The Knight of Diamonds.zip"):
    return service.start(path, game.pid, game.pid, os.getuid())


def test_synced_game_is_watched_then_pushed_once_it_exits(spawn):
    calls = Calls()
    service = calls.service()
    game = spawn()
    assert _start(service, game) == (SYNCED, 1006)
    assert calls.written == [1006]
    assert service.running() == [("/roms/nes/Wizardry - The Knight of Diamonds.zip", 1006, game.pid)]
    assert calls.pushes == []
    game.kill()
    game.wait()
    assert calls.pushed.wait(5)
    assert calls.pushes == [1006]
    assert service.running() == []


def test_unmatched_game_is_not_watched(spawn):
    calls = Calls(rom=None)
    service = calls.service()
    game = spawn()
    assert _start(service, game) == (UNMATCHED, 0)
    assert calls.pulls == [] and service.running() == []
    game.kill()
    game.wait()
    assert not calls.pushed.wait(0.3)


def test_lookup_failure_starts_offline_and_watches_nothing(spawn):
    """RomM unreachable: the game starts with this device's saves; the background sync pushes later."""
    calls = Calls(rom=ConnectionError("no route to host"))
    service = calls.service()
    assert _start(service, spawn()) == (OFFLINE, 0)
    assert service.running() == []


def test_pull_past_the_deadline_writes_nothing_but_still_pushes(spawn):
    calls = Calls()
    calls.release.clear()  # RomM is slow
    service = calls.service(deadline=0.2)
    game = spawn()
    started = time.monotonic()
    assert _start(service, game) == (OFFLINE, 1006)
    assert time.monotonic() - started < 1.5
    calls.release.set()  # RomM answers after the game has started
    time.sleep(0.2)
    assert calls.written == []  # the gate was closed: nothing written under a running game
    game.kill()
    game.wait()
    assert calls.pushed.wait(5) and calls.pushes == [1006]


def test_push_waits_for_the_pull_to_end(spawn):
    """A game that exits before the pull has finished talking to RomM is pushed only after it."""
    calls = Calls()
    calls.release.clear()
    service = calls.service(deadline=0.1)
    game = spawn()
    _start(service, game)
    game.kill()
    game.wait()
    assert not calls.pushed.wait(0.4)
    calls.release.set()
    assert calls.pushed.wait(5)


def test_second_start_of_the_same_path_is_told_it_is_running(spawn):
    calls = Calls()
    service = calls.service()
    first, second = spawn(), spawn()
    assert _start(service, first) == (SYNCED, 1006)
    assert _start(service, second) == (RUNNING, 1006)
    assert calls.pulls == [1006]


def test_same_rom_under_another_path_is_running_and_not_watched(spawn):
    calls = Calls()
    service = calls.service()
    first, second = spawn(), spawn()
    assert _start(service, first, "/a/Wizardry.zip") == (SYNCED, 1006)
    assert _start(service, second, "/b/Wizardry.zip") == (RUNNING, 1006)
    assert [g[2] for g in service.running()] == [first.pid]
    second.kill()
    second.wait()
    assert not calls.pushed.wait(0.3)  # only the first copy's exit pushes


def test_a_finished_game_is_nobodys_twin(spawn):
    calls = Calls()
    service = calls.service()
    first = spawn()
    _start(service, first)
    first.kill()
    first.wait()
    assert calls.pushed.wait(5)
    assert _start(service, spawn()) == (SYNCED, 1006)


# check_pid: a caller may only have itself or one of its parents watched.

def test_check_pid_accepts_the_caller_and_its_parents(spawn):
    child = spawn()
    assert check_pid(child.pid, child.pid, os.getuid()) == proctree.start_time(child.pid)
    assert check_pid(os.getpid(), child.pid, os.getuid()) == proctree.start_time(os.getpid())


def test_check_pid_refuses_an_unrelated_process(spawn):
    a, b = spawn(), spawn()
    with pytest.raises(InvalidPid, match="not the caller"):
        check_pid(a.pid, b.pid, os.getuid())


def test_check_pid_refuses_a_child_of_the_caller(spawn):
    child = spawn()
    with pytest.raises(InvalidPid):
        check_pid(child.pid, os.getpid(), os.getuid())


def test_check_pid_refuses_another_user_and_missing_processes(spawn):
    child = spawn()
    with pytest.raises(InvalidPid, match="uid"):
        check_pid(child.pid, child.pid, os.getuid() + 1)
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    with pytest.raises(InvalidPid, match="no process"):
        check_pid(gone.pid, gone.pid, os.getuid())


def test_is_ancestor(spawn):
    child = spawn()
    assert proctree.is_ancestor(child.pid, child.pid)
    assert proctree.is_ancestor(os.getpid(), child.pid)
    assert not proctree.is_ancestor(child.pid, os.getpid())


# The launch index, read backwards: which ROM to ask RomM about.

def test_lookup_finds_a_unique_entry(tmp_path, monkeypatch):
    monkeypatch.setenv(library.CACHE_ENV, str(tmp_path))
    assert library.lookup("nes", "Wizardry.zip") is None  # no index yet
    library.remember([(library.LocalRom("nes", tmp_path / "Wizardry.zip"), GAME)])
    assert library.lookup("nes", "Wizardry.zip") == 1006
    assert library.lookup("snes", "Wizardry.zip") is None


def test_lookup_gives_nothing_for_an_ambiguous_entry(tmp_path, monkeypatch):
    monkeypatch.setenv(library.CACHE_ENV, str(tmp_path))
    local = library.LocalRom("nes", tmp_path / "Wizardry.zip")
    library.remember([(local, GAME), (local, rom(7, "nes", "Wizardry.zip"))])
    assert library.lookup("nes", "Wizardry.zip") is None


# The bus side, on a private dbus-daemon.

@pytest.fixture
def private_bus(tmp_path):
    daemon = shutil.which("dbus-daemon")
    if not daemon or not shutil.which("busctl"):
        pytest.skip("needs dbus-daemon and busctl")
    config = tmp_path / "bus.conf"
    config.write_text(f"""<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:path={tmp_path}/bus</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
""")
    proc = subprocess.Popen([daemon, f"--config-file={config}", "--nofork"])
    address = f"unix:path={tmp_path}/bus"
    for _ in range(100):
        if (tmp_path / "bus").exists():
            break
        time.sleep(0.02)
    yield address
    proc.kill()
    proc.wait()


def _busctl(address, *args, timeout=10):
    return subprocess.run(["busctl", f"--address={address}", *args], capture_output=True, text=True,
                          timeout=timeout)


def test_start_and_running_over_dbus(private_bus):
    calls = Calls()
    ready = threading.Event()
    games.serve(calls.service(), bus=private_bus, ready=ready)
    assert ready.wait(5)

    # pid 1 is an ancestor of every caller, but not this user's: refused.
    out = _busctl(private_bus, "call", games.BUS_NAME, games.OBJECT_PATH, games.INTERFACE, "Start",
                  "su", "/roms/nes/Wizardry.zip", "1")
    assert out.returncode != 0 and "uid" in out.stderr, out.stderr
    assert calls.pulls == []

    # AppRun's call, as it makes it: the shell execs busctl, so `$$` is the caller's own pid.
    sh = subprocess.run(
        ["sh", "-c", f'exec busctl --address={private_bus} call {games.BUS_NAME} {games.OBJECT_PATH} '
                     f'{games.INTERFACE} Start su /roms/nes/Wizardry.zip $$'],
        capture_output=True, text=True, timeout=10)
    assert sh.returncode == 0, sh.stderr
    assert sh.stdout.strip() == 'sx "synced" 1006'

    # The game (the shell, exec'd into busctl) has exited: the push follows.
    assert calls.pushed.wait(5)
    running = _busctl(private_bus, "call", games.BUS_NAME, games.OBJECT_PATH, games.INTERFACE, "Running")
    assert running.stdout.strip() == "a(sxu) 0"
    assert games.running_games(bus=private_bus) == []

    intro = _busctl(private_bus, "introspect", games.BUS_NAME, games.OBJECT_PATH)
    assert intro.returncode == 0 and ".Start" in intro.stdout


def test_running_games_is_none_without_the_service(private_bus):
    assert games.running_games(bus=private_bus) is None


def test_start_client_over_dbus(private_bus, spawn):
    calls = Calls()
    ready = threading.Event()
    games.serve(calls.service(), bus=private_bus, ready=ready)
    assert ready.wait(5)
    # This process calls, and names itself: as `play` does.
    assert games.start("/roms/nes/Wizardry.zip", os.getpid(), bus=private_bus) == (SYNCED, 1006)
    assert games.start("/roms/nes/Wizardry.zip", os.getpid(), bus=private_bus) == (RUNNING, 1006)
    assert RUNNING_ROM_IDS(bus=private_bus) == {1006}
    # Refused (not the caller's): no answer, so the game starts unsynced.
    assert games.start("/roms/nes/Other.zip", spawn().pid, bus=private_bus) is None


def test_start_client_without_the_service(private_bus):
    assert games.start("/roms/nes/Wizardry.zip", os.getpid(), bus=private_bus) is None
