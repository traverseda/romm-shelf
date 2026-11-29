"""The sync lock spans processes, not only threads (#2b42966).

Measured before this change: `SYNC_LOCK` was an `RLock`, so its own comment ("One process, one sync at
a time") only held inside one interpreter. On the Deck two installs run side by side - the AppImage a
Steam shortcut execs and the uv wheel the user unit runs - and nothing stopped either from syncing the
same ROM at the same moment. These tests hold the real file lock from a second process and check what
the first one does about it.
"""

import json
import os
import subprocess
import sys
import time

import pytest

from romm_shelf import service

# What the other process does: take the flock, say who it is, sit on it.
HOLDER = """
import fcntl, json, os, sys, time
path, what, hold = sys.argv[1], sys.argv[2], float(sys.argv[3])
fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
os.ftruncate(fd, 0)
os.write(fd, json.dumps({"pid": os.getpid(), "what": what, "since": "by-hand"}).encode())
print("held", flush=True)
time.sleep(hold)
"""


@pytest.fixture
def lock_path(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return service.sync_lock_path()


def _holder(lock_path: str, what: str, hold: float) -> subprocess.Popen:
    child = subprocess.Popen([sys.executable, "-c", HOLDER, str(lock_path), what, str(hold)],
                             stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held", "the other process never got the lock"
    return child


def test_the_lock_file_sits_in_the_runtime_folder(lock_path, tmp_path):
    """One device-wide path, next to the play locks: `$XDG_RUNTIME_DIR/romm-shelf/sync.lock`."""
    assert lock_path == tmp_path / "romm-shelf" / "sync.lock"


def test_a_nested_call_joins_the_holder_instead_of_waiting(lock_path):
    """`switch_slot` holds the device lock across the syncs it starts; nesting must not deadlock."""
    with service.device_sync("slot switch to base-save"):
        assert service._holder["depth"] == 1
        with service.device_sync("slot switch: push before base-save"):
            assert service._holder["depth"] == 2
        assert service._holder["depth"] == 1
    assert service._holder["depth"] == 0


def test_another_process_holding_the_lock_makes_us_name_it(lock_path):
    """Waiting has a limit, and the answer says who to go look at."""
    child = _holder(lock_path, "installing rom 3001", 5)
    try:
        started = time.monotonic()
        with pytest.raises(service.SyncBusy) as got:
            with service.device_sync("manual", wait=0.3):
                pass
        waited = time.monotonic() - started
    finally:
        child.terminate()
        child.wait()
    assert 0.3 <= waited < 2.0, f"waited {waited:.2f} s"
    message = str(got.value)
    assert f"pid {child.pid}" in message
    assert "installing rom 3001" in message
    assert "waited 0.3 s" in message


def test_a_second_process_waits_then_gets_the_lock(lock_path):
    """The wait is a queue, not a refusal: once the other process lets go, this one runs."""
    child = _holder(lock_path, "the UI's sync badges", 0.7)
    started = time.monotonic()
    try:
        with service.device_sync("manual"):
            waited = time.monotonic() - started
            assert waited >= 0.5, f"took the lock after only {waited:.2f} s"
            written = json.loads(lock_path.read_text())
            assert written["pid"] == os.getpid()
            assert written["what"] == "manual"
    finally:
        child.wait()


def test_releasing_leaves_the_lock_file_in_place(lock_path):
    """Deleting the file would let two processes lock two inodes and both sync."""
    with service.device_sync("manual"):
        pass
    assert lock_path.exists()
