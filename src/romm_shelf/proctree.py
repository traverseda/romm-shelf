"""Wait for a process and everything it starts to exit, from outside its tree.

Steam's "Exit game" signals every process it started and SIGKILLs what's left soon after
(steam-runtime-supervisor --terminate-when-signaled), so `play` can be gone before its push after
the game is done. The background service, which Steam didn't start, watches the tree instead and
pushes the saves once the last process is gone (design.md § When sync runs).

A process is known by its pid and start time, so a reused pid is never mistaken for it.
Descendants are collected while their parent lives: once it dies they are reparented and
the link is lost.
"""

import time
from pathlib import Path

PROC = Path("/proc")


def _stat(pid: int, proc: Path = PROC) -> tuple[int, str, int] | None:
    """(parent pid, state, start time) of a process, or None if it is gone."""
    try:
        raw = (proc / str(pid) / "stat").read_text()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    fields = raw[raw.rindex(")") + 2:].split()  # the name, in parentheses, may hold spaces
    return int(fields[1]), fields[0], int(fields[19])


def _alive(pid: int, start: int, proc: Path = PROC) -> bool:
    stat = _stat(pid, proc)
    return stat is not None and stat[1] not in ("Z", "X") and stat[2] == start


def _children(parents: set[int], proc: Path = PROC) -> dict[int, int]:
    """{pid: start time} of every live process whose parent is in `parents`."""
    found = {}
    for entry in proc.iterdir():
        if entry.name.isdigit() and (stat := _stat(int(entry.name), proc)):
            if stat[0] in parents and stat[1] not in ("Z", "X"):
                found[int(entry.name)] = stat[2]
    return found


def wait(pid: int, poll: float = 0.2, proc: Path = PROC) -> None:
    """Return once `pid` and every descendant seen while it ran have exited."""
    stat = _stat(pid, proc)
    if stat is None:
        return
    watched = {pid: stat[2]}
    while True:
        live = {p for p, start in watched.items() if _alive(p, start, proc)}
        if not live:
            return
        for p, start in _children(live, proc).items():
            watched.setdefault(p, start)
        time.sleep(poll)
