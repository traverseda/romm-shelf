"""One sync entry point shared by the CLI, the ES-DE hooks and the UI (design.md § Parity)."""

import dataclasses
import fcntl
import json
import os
import shutil
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Literal

from loguru import logger

from romm_shelf import games, slots
from romm_shelf.adapters import Adapter, DiscReader, LocalSave, SaveFirstAdapter
from romm_shelf.auth import Session
from romm_shelf.execute import Gate, Step, _root_for, backup, plan_marks, plan_saves, plan_states, run
from romm_shelf.layout import RetroDeckLayout
from romm_shelf.library import LocalRom, match, remember, scan_local
from romm_shelf.romm import Rom, RommClient, ServerState
from romm_shelf.sync import LocalInventory, inventory, negotiate_payload

# Two syncs touching the same files at once (a hook firing during a manual
# sync, say) would race. SYNC_LOCK covers one process; device_sync adds the file
# lock that covers the whole device. Both are reentrant: a slot switch holds them
# across the syncs it runs.
SYNC_LOCK = RLock()
PLAN_WAIT_SEC = 5.0
"""A plan asks for the lock briefly, so badges never sit behind another process's download."""
SYNC_WAIT_SEC = 300.0
"""An apply queues rather than racing: a long install should not stall a save pull."""


class SyncBusy(RuntimeError):
    """Another process on this device holds the sync lock (#2b42966)."""


def sync_lock_path() -> Path:
    from romm_shelf.emulators import runtime_dir  # one runtime folder for both (see patches.py:70)

    path = runtime_dir() / "sync.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


_holder: dict[str, object] = {"fd": None, "depth": 0}


def _holder_note(path: Path) -> str:
    """What the holder wrote about itself; best effort."""
    try:
        info = json.loads(path.read_text() or "{}")
    except (OSError, ValueError):
        return "it did not say what it is doing"
    return f"pid {info.get('pid')}, {info.get('what', '?')!r}, since {info.get('since', '?')}"


@contextmanager
def device_sync(what: str, wait: float = SYNC_WAIT_SEC):
    """One sync at a time on this device, across every process (#2b42966).

    SYNC_LOCK alone only ever covered the calling process, which is the whole reason sync could
    corrupt itself on the Deck: two installs run there - the AppImage a Steam shortcut execs and the
    uv wheel the user unit runs - and each took save actions whenever it liked. An flock on
    `$XDG_RUNTIME_DIR/romm-shelf/sync.lock` makes the device the unit of exclusion, not the process.

    The file is left in place when the lock is released: deleting it would let a waiting process
    lock a new inode while another still held the old one, and both would sync. A nested call joins
    the holder instead of waiting again, because `switch_slot` holds this across the syncs it starts.
    """
    with SYNC_LOCK:
        if _holder["depth"]:
            _holder["depth"] += 1
            try:
                yield
            finally:
                _holder["depth"] -= 1
            return
        path = sync_lock_path()
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise SyncBusy(f"another sync holds the device lock ({_holder_note(path)}); "
                                   f"waited {wait:g} s") from None
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pid": os.getpid(), "what": what,
                                 "since": datetime.now(UTC).isoformat(timespec="seconds")}).encode() + b"\n")
        _holder["fd"], _holder["depth"] = fd, 1
        try:
            yield
        finally:
            _holder["fd"], _holder["depth"] = None, 0
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
NEGOTIATE_BATCH = 500
STATES_BATCH = 500  # RomM's maxItems for rom_ids on GET /api/states


@dataclass
class SyncResult:
    steps: list[Step] = field(default_factory=list)
    done: int = 0
    failed: int = 0
    unmatched: list[LocalSave] = field(default_factory=list)
    """Saves that match no RomM ROM (full syncs only): never uploaded."""
    unresolved: dict[int, list[str]] = field(default_factory=dict)
    """Games whose save slot RomM's marks don't settle, with the slots to choose from: left alone."""


def resolve_slots(client: RommClient, device_id: str, rom_ids: list[int], adapters: list[Adapter],
                  ) -> tuple[dict[int, str | None], dict[int, list[slots.ServerSave]]]:
    """The save slot each game is on here (None: unknown), and its slotted saves on RomM."""
    rows = client.save_rows(rom_ids, device_id=device_id) if rom_ids else []
    by = slots.by_rom(slots.server_saves(rows, device_id, {a.emulator for a in adapters}))
    return {i: slots.active(by.get(i, [])) for i in rom_ids}, by


def apply_slots(inv: LocalInventory, active: dict[int, str | None]) -> LocalInventory:
    """Saves under the slot their game is on; games with an unknown slot are left out."""
    known = {i for i, a in active.items() if a is not None}
    return LocalInventory(
        saves=[(rom, dataclasses.replace(s, slot=slots.compose(active[rom.id], s.slot)))
               for rom, s in inv.saves if rom.id in known],
        states=[(rom, s) for rom, s in inv.states if rom.id in known],
        unmatched=inv.unmatched)


def rom_for_path(path: str | Path, layout: RetroDeckLayout, matched: list[tuple[LocalRom, Rom]]) -> Rom | None:
    """The RomM ROM for a path ES-DE passes to a hook, e.g. roms/psx/Game/Game.cue."""
    try:
        system, entry = Path(path).relative_to(layout.roms).parts[:2]
    except ValueError:
        return None
    for local, remote in matched:
        if local.system == system and local.name == entry:
            return remote
    return None


@dataclass(frozen=True)
class SyncRequest:
    """What one sync covers and why it was asked for (#ae25171).

    Callers build this instead of choosing keyword combinations, so the six flags a sync used to
    take are named once here. `scope` is None for every ROM on this device; `reason` goes into the
    log line, so a sync in the record says who asked for it.
    """
    scope: Sequence[int] | None = None
    reason: str = "asked for"
    restore: bool = False
    """Also pull saves this device synced before, under other slots (design.md § Save slots)."""
    mode: Literal["plan", "apply"] = "apply"
    states: bool = True
    """Still a switch per request: save states have no baseline yet (#970a2b1, todo.md)."""


def request_sync(
    session: Session, client: RommClient, layout: RetroDeckLayout, adapters: list[Adapter],
    request: SyncRequest, *, remote: list[Rom] | None = None,
    progress: Callable[[SyncResult, Step, str | None], None] | None = None,
    gate: Gate | None = None,
) -> SyncResult:
    """Ask for a sync: the one entry point (#ae25171).

    The caller states scope, reason and mode in a SyncRequest; SyncService owns matching, save
    slots, negotiation batching, planning and execution. `remote` is the RomM ROMs already in
    hand - an installed game's Play and the UI's library both have some - and without it the
    whole library gets read (the fetch-width question in todo.md)."""
    scope = "every ROM on this device" if request.scope is None else \
        "ROM " + ", ".join(str(i) for i in request.scope)
    logger.info("sync: {} ({})", request.reason, scope)
    return SyncService(session, client, layout, adapters).sync(request, remote=remote,
                                                               progress=progress, gate=gate)


class SyncService:
    """The one pipeline that turns what is installed here plus RomM into a plan, and runs it.

    Matching, save-slot resolution, batching, planning and execution live in this object, so a
    caller chooses nothing beyond its SyncRequest (#ae25171). `device_sync` covers every stage: a
    plan reads files that execution writes, and the lock is held across processes as well as threads
    (#2b42966). Which process may start one is still open, with the session bus as today's owner.
    """

    def __init__(self, session: Session, client: RommClient, layout: RetroDeckLayout,
                 adapters: list[Adapter]) -> None:
        self.session, self.client, self.layout, self.adapters = session, client, layout, adapters
        self.by_emulator = {a.emulator: a for a in adapters}

    def sync(self, request: SyncRequest, *, remote: list[Rom] | None = None,
             progress: Callable[[SyncResult, Step, str | None], None] | None = None,
             gate: Gate | None = None) -> SyncResult:
        """Plan a sync and, unless the request plans only, run it.

        `gate` is for one game's pull before it runs (execute.Gate): its local files change
        together, and only while the gate is open, so a gated sync must name one ROM."""
        ids = list(request.scope) if request.scope is not None else None
        if gate is not None and (ids is None or len(ids) != 1):
            raise ValueError("a gated sync is one game's")
        plan_only = request.mode == "plan"
        # A plan waits briefly for the device lock; an apply queues (#2b42966).
        with device_sync(request.reason, wait=PLAN_WAIT_SEC if plan_only else SYNC_WAIT_SEC):
            remote = list(remote if remote is not None else self.client.roms())
            m = match(scan_local(self.layout.roms), remote)
            if not plan_only:  # a plan changes nothing, not even the cache
                remember(m.matched)
            matched = [(l, r) for l, r in m.matched if ids is None or r.id in ids]
            in_scope = [r for r in remote if ids is None or r.id in ids]
            locals_by_id = {r.id: l for l, r in matched}
            reader = DiscReader(self.client, locals_by_id)
            inv = inventory(matched, self.adapters, self.layout, remote=in_scope, reader=reader)
            roms_by_id = {r.id: r for r in in_scope}

            def restore_to(op, adapter) -> Path | None:
                # A save RomM has for a game that isn't installed here: save-first adapters know where it goes.
                if not isinstance(adapter, SaveFirstAdapter) or op.rom_id not in roms_by_id:
                    return None
                return adapter.restore_path(roms_by_id[op.rom_id], self.layout, reader, slots.key(op.slot))

            # Saves of games that aren't installed count too (design.md § Finding saves from the save side).
            all_ids = sorted(set(locals_by_id) | {r.id for r, _ in inv.saves} | {r.id for r, _ in inv.states})
            # Each game's saves go up and come down under the save slot it's on (design.md § Save slots).
            active, server_saves = resolve_slots(self.client, self.session.device_id, all_ids, self.adapters)
            unresolved = {i: slots.candidates(server_saves.get(i, [])) for i, a in active.items() if a is None}
            # Keeping this device's slot marks on each slot's newest save is a RomM write of its own,
            # so it is planned here and carried out with the other steps (#12f59c6).
            mark_steps = plan_marks(roms_by_id, [(rom_id, row) for rom_id, current in active.items()
                                                 if current is not None
                                                 for row in slots.remarks(server_saves.get(rom_id, []), current)],
                                    "untrack")
            inv = apply_slots(inv, active)
            scoped = [i for i in all_ids if i not in unresolved]
            slot_of = {i: a for i, a in active.items() if a is not None}
            sessions = self._negotiate(inv, scoped, request.restore, locals_by_id, roms_by_id, slot_of, restore_to)
            result = SyncResult(steps=[s for _, steps in sessions for s in steps],
                                unmatched=inv.unmatched if ids is None else [], unresolved=unresolved)
            for rom_id, names in unresolved.items():
                logger.warning("ROM {}: save slot unknown ({}); its saves are left alone until one is chosen",
                               rom_id, ", ".join(map(slots.label, names)))
            state_steps = self._states(inv, ids, locals_by_id, matched, unresolved, slot_of, request.states)
            result.steps += state_steps
            result.steps += mark_steps  # every RomM write shows in the plan before it happens
            if plan_only:
                for session_id, _ in sessions:
                    self.client.complete_session(session_id, completed=0, failed=0)
                return result
            # States and slot marks are outside RomM's sync sessions; they run with the last batch.
            sessions[-1][1].extend(state_steps)
            sessions[-1][1].extend(mark_steps)

            def on_step(step: Step, error: str | None) -> None:
                if error:
                    result.failed += 1
                else:
                    result.done += 1
                if progress:
                    progress(result, step, error)

            for session_id, steps in sessions:  # one game is one session, so a gate covers all of it
                run(steps, self.client, device_id=self.session.device_id, layout=self.layout,
                    session_id=session_id, on_step=on_step, gate=gate)
            return result

    def _negotiate(self, inv: LocalInventory, ids: list[int], restore: bool, locals_by_id: dict[int, LocalRom],
                   roms_by_id: dict[int, Rom], slot_of: dict[int, str], restore_to) -> list[tuple[int, list[Step]]]:
        """One RomM sync session per batch of at most 500 ROM ids (#1a72f3e).

        Each batch carries only its own ROMs' saves. Saves of games that aren't installed count
        too (design.md § Finding saves from the save side)."""
        sessions: list[tuple[int, list[Step]]] = []
        for i in range(0, max(len(ids), 1), NEGOTIATE_BATCH):
            payload = negotiate_payload(inv, self.adapters, device_id=self.session.device_id,
                                        rom_ids=ids[i:i + NEGOTIATE_BATCH])
            payload.restore_unlisted = restore
            response = self.client.negotiate(payload)
            # Other slots' saves are offered as downloads too (this device never synced them): not ours.
            response.operations = [op for op in response.operations if op.slot is None
                                   or slots.split(op.slot)[0] == slot_of.get(op.rom_id, slots.DEFAULT)]
            sessions.append((response.session_id,
                             plan_saves(response, inv, locals_by_id, self.by_emulator, self.layout,
                                        restore=restore_to, roms=roms_by_id)))
        return sessions

    def _states(self, inv: LocalInventory, ids: list[int] | None, locals_by_id: dict[int, LocalRom],
                matched: list[tuple[LocalRom, Rom]], unresolved: dict[int, list[str]], slot_of: dict[int, str],
                states: bool) -> list[Step]:
        """Plan save states, which sit outside RomM's sync sessions.

        A full sync only checks ROMs that have local states; a targeted sync (a hook, or --rom)
        also looks for states to pull. The check is one request per batch of at most 500 ROMs
        rather than one per game (#be4ae70)."""
        if not states:
            return []
        with_local = {r.id for r, _ in inv.states}
        check = with_local if ids is None else with_local | (set(locals_by_id) - set(unresolved))
        server = self._state_rows(check)
        missing = {rid: locals_by_id[rid] for rid in check - with_local}
        roms = {r.id: r for _, r in matched}
        return plan_states(inv, server, self.session.device_id, missing=missing, roms=roms,
                           adapters=self.by_emulator, layout=self.layout, slot_of=slot_of)

    def _state_rows(self, ids: set[int]) -> dict[int, list[ServerState]]:
        """The server's states for these ROMs, grouped by ROM.

        RomM takes at most 500 `rom_ids` per request (docs/reference/romm-openapi-5.4.1.json), so a
        big library is a few requests, never one per game (#be4ae70): the Deck's 35 local states
        used to cost 35 calls."""
        rows: dict[int, list[ServerState]] = {}
        ordered = sorted(ids)
        for i in range(0, max(len(ordered), 1), STATES_BATCH):
            for s in self.client.states_for(ordered[i:i + STATES_BATCH]):
                rows.setdefault(s.rom_id, []).append(s)
        return {rid: rows.get(rid, []) for rid in ids}


@dataclass
class SwitchResult:
    plan: slots.Switch
    pushed: SyncResult | None = None
    pulled: SyncResult | None = None


class SwitchFailed(RuntimeError):
    pass


def switch_slot(
    session: Session, client: RommClient, layout: RetroDeckLayout, adapters: list[Adapter], rom: Rom,
    target: str, *, new: bool = False, plan_only: bool = False, remote: list[Rom] | None = None,
    progress: Callable[[str], None] | None = None,
) -> SwitchResult:
    """Put one game on another save slot (design.md § Save slots).

    In order: push its saves to the slot it's on; for an existing slot, move its local files
    aside (backup) and, for a new one, copy them to it on RomM; mark the slot on RomM; pull
    the slot. Stopped at any point, the next sync or `play` pulls the right slot, because the
    local files are gone before the mark moves. The plan's track/untrack lists are for
    printing: the marks are worked out again after the push, which may add a save, and they run
    as planned steps (execute.plan_marks).
    """
    say = progress or (lambda line: None)
    name = rom.name or rom.fs_name_no_ext
    device = session.device_id
    if not plan_only and rom.id in games.running_rom_ids():
        raise SwitchFailed(f"{name} is running; close it first")
    with device_sync(f"slot switch to {slots.label(target)}"):
        remote = list(remote if remote is not None else [rom])
        matched = [(l, r) for l, r in match(scan_local(layout.roms), remote).matched if r.id == rom.id]
        inv = inventory(matched, adapters, layout, remote=[rom],
                        reader=DiscReader(client, {r.id: l for l, r in matched}))
        files = [s for r, s in inv.saves + inv.states if r.id == rom.id]
        emulators = {a.emulator for a in adapters}

        def server() -> list[slots.ServerSave]:
            return slots.server_saves(client.save_rows([rom.id], device_id=device), device, emulators)

        plan = slots.plan_switch(rom.id, name, server(), target, new=new, local=[str(s.path) for s in files])
        result = SwitchResult(plan)
        if plan_only:
            return result
        if plan.current == target:
            say(f"{name} is already on slot {slots.label(target)}: pulling it")
            result.pulled = request_sync(session, client, layout, adapters,
                                         SyncRequest([rom.id], f"slot switch to {slots.label(target)}, already there",
                                                     restore=True),
                                         remote=remote)
            return result

        # 1. Nothing here may be lost: the saves go up to the slot they belong to first.
        if plan.current is None:
            say("current slot unknown: uploading local saves as archival saves")
            steps = [Step("archive", rom, s.path, "save slot unknown", local=s) for r, s in inv.saves if r.id == rom.id]
            _, failed = run(steps, client, device_id=device, layout=layout, session_id=None)
            if failed:
                raise SwitchFailed(f"{failed} archival upload(s) failed; nothing switched")
        else:
            say(f"pushing saves to slot {slots.label(plan.current)}")
            result.pushed = request_sync(session, client, layout, adapters,
                                         SyncRequest([rom.id], f"slot switch: push before {slots.label(target)}"),
                                         remote=remote)
            if result.pushed.failed or rom.id in result.pushed.unresolved:
                raise SwitchFailed(f"pushing {name}'s saves failed; nothing switched")

        # 2. A new slot starts as a copy; an existing one replaces the local files.
        if new:
            say(f"copying saves to new slot {slots.label(target)}")
            reason = f"a copy for new slot {slots.label(target)}"
            copies = [Step("upload", rom, s.path, reason,
                           local=dataclasses.replace(s, slot=slots.compose(target, s.slot)))
                      for r, s in inv.saves if r.id == rom.id]
            copies += [Step("push-state", rom, s.path, reason, local=s,
                            labels=tuple(slots.state_labels(target)))
                       for r, s in inv.states if r.id == rom.id]
            if run(copies, client, device_id=device, layout=layout, session_id=None)[1]:
                raise SwitchFailed(f"copying to slot {slots.label(target)} failed; nothing switched")
        else:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            for s in files:
                if s.path.exists():
                    say(f"moving aside {s.path}")
                    backup(s.path, _root_for(s.path, layout), stamp)
                    _remove(s.path)

        # 3. The mark: RomM now says this device is on `target`.
        track, untrack = slots.marks(server(), target)
        marks = (plan_marks({rom.id: rom}, [(rom.id, i) for i in track], "track")
                 + plan_marks({rom.id: rom}, [(rom.id, i) for i in untrack], "untrack"))
        run(marks, client, device_id=device, layout=layout, session_id=None)
        say(f"{name} is on slot {slots.label(target)}")

        # 4. Pull what the slot has (restore: also saves this device synced before, under it).
        if not new:
            result.pulled = request_sync(session, client, layout, adapters,
                                         SyncRequest([rom.id], f"slot switch to {slots.label(target)}", restore=True),
                                         remote=remote)
        return result


def _remove(path: Path) -> None:
    shutil.rmtree(path) if path.is_dir() else path.unlink()
