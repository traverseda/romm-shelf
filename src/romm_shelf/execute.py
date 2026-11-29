"""Turning a server's sync answer into steps, and carrying them out.

`plan_*` functions are pure: they decide what to do and touch nothing. `run`
does it. Every file a download would replace is first copied to a timestamped
backup folder beside the saves, so no step can lose data.
"""

import hashlib
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from loguru import logger

from romm_shelf import archive, slots
from romm_shelf.adapters import Adapter, LocalSave
from romm_shelf.layout import RetroDeckLayout
from romm_shelf.library import LocalRom
from romm_shelf.romm import NegotiateResponse, Rom, RommClient, ServerState, SyncOperation
from romm_shelf.sync import LocalInventory

BACKUP_DIR = ".romm-shelf-backup"
STATE_LABEL = "romm-shelf:device:{}"

Action = Literal["upload", "download", "archive", "backup-only", "push-state", "pull-state", "flag",
                 "track", "untrack"]


@dataclass(frozen=True)
class Step:
    action: Action
    rom: Rom
    path: Path
    reason: str
    op: SyncOperation | None = None
    local: LocalSave | None = None
    server_state: ServerState | None = None
    labels: tuple[str, ...] = ()
    """Extra labels for a state it uploads: the save slot in use (design.md § Save slots)."""
    save_row: int | None = None
    """The RomM save row a track/untrack step marks or unmarks (slots.marks, slots.remarks)."""

    def describe(self) -> str:
        return f"{self.action:11} {self.rom.id:>6}  {self.path.name}  ({self.reason})"


def plan_saves(
    response: NegotiateResponse, inv: LocalInventory, locals_by_id: dict[int, LocalRom],
    adapters: dict[str, Adapter], layout: RetroDeckLayout,
    restore: Callable[[SyncOperation, Adapter], Path | None] | None = None,
    roms: dict[int, Rom] | None = None,
) -> list[Step]:
    """`restore` finds a place for a save of a game that isn't installed (save-first adapters)."""
    # RomM pairs saves on (rom_id, slot) and renames files it stores (it appends an
    # upload timestamp), so the server's file_name never identifies a local file.
    by_key = {(rom.id, s.slot): (rom, s) for rom, s in inv.saves}
    roms = {**(roms or {}), **{rom.id: rom for rom, _ in inv.saves}}
    steps = []
    for op in response.operations:
        hit = by_key.get((op.rom_id, op.slot))
        if op.action == "no_op":
            continue
        if op.action == "upload" and hit:
            steps.append(Step("upload", hit[0], hit[1].path, op.reason, op, hit[1]))
        elif op.action == "conflict" and hit:
            # Keep both: the local copy goes up as an archival (slot-less) save and stays in place.
            steps.append(Step("archive", hit[0], hit[1].path, "conflict: " + op.reason, op, hit[1]))
        elif op.action == "download":
            local = locals_by_id.get(op.rom_id)
            adapter = adapters.get(op.emulator or "")
            path = None
            if hit:
                path = hit[1].path
            elif local and adapter:
                path = adapter.target_path(local, layout, "save", op.file_name, slots.key(op.slot))
            if path is None and adapter and restore:
                path = restore(op, adapter)
            if path is None:
                logger.warning("no local place for save {} of rom {}", op.file_name, op.rom_id)
                continue
            rom = roms.get(op.rom_id) or hit and hit[0]
            steps.append(Step("download", rom or _stub(op.rom_id), path, op.reason, op))
        elif op.action == "delete" and hit:
            # Deleted on the server: move the local copy into the backup folder rather than unlinking it.
            steps.append(Step("backup-only", hit[0], hit[1].path, op.reason, op, hit[1]))
    return steps


def plan_states(
    inv: LocalInventory, server: dict[int, list[ServerState]], device_id: str, *,
    missing: dict[int, LocalRom] | None = None, roms: dict[int, Rom] | None = None,
    adapters: dict[str, Adapter] | None = None, layout: RetroDeckLayout | None = None,
    slot_of: dict[int, str] | None = None,
) -> list[Step]:
    """design.md § States: push our newer states; pull only when nothing is local; flag the rest.

    `missing` holds ROMs with no local state at all; for those the newest server
    state of an emulator we have an adapter for is pulled. `slot_of` is the save slot
    each ROM is on; only states of that slot count (design.md § Save slots).
    """
    label = STATE_LABEL.format(device_id)
    slot_of = slot_of or {}
    server = {rid: [st for st in sts if slots.state_slot(st.labels) == slot_of.get(rid, slots.DEFAULT)]
              for rid, sts in server.items()}
    steps = []
    for rom_id, local in (missing or {}).items():
        usable = [st for st in server.get(rom_id, []) if st.emulator in (adapters or {})]
        if not usable:
            continue
        newest = max(usable, key=lambda st: st.updated_at)
        path = adapters[newest.emulator].target_path(local, layout, "state", newest.file_name)
        steps.append(Step("pull-state", roms[rom_id], path, "no local state", server_state=newest))
    for rom, s in inv.states:
        mine = [st for st in server.get(rom.id, []) if label in st.labels
                and st.emulator == s.emulator and st.file_name == s.path.name]
        mtime = datetime.fromtimestamp(s.path.stat().st_mtime, UTC)
        if not mine or mtime > mine[0].updated_at:
            steps.append(Step("push-state", rom, s.path, "local state is newer" if mine else "not on server",
                              local=s, server_state=mine[0] if mine else None,
                              labels=tuple(slots.state_labels(slot_of.get(rom.id, slots.DEFAULT)))))
        others = [st for st in server.get(rom.id, []) if label not in st.labels
                  and st.file_name == s.path.name and st.updated_at > mtime]
        if others:
            steps.append(Step("flag", rom, s.path, "a newer state from another device exists",
                              server_state=max(others, key=lambda st: st.updated_at)))
    return steps


def _stub(rom_id: int) -> Rom:
    return Rom(id=rom_id, platform_id=0, platform_fs_slug="?", fs_name="?", fs_name_no_ext="?", fs_size_bytes=0)


def backup(path: Path, root: Path, stamp: str) -> Path | None:
    if not path.exists():
        return None
    try:
        relative = path.relative_to(root)
    except ValueError:
        # A packaged game's generated data lives outside the layout, under XDG_DATA_HOME.
        # Keep the full path below the backup folder so equally named files can't collide.
        relative = Path("external", *path.parts[1:])
    dest = root / BACKUP_DIR / stamp / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if path.is_dir():
        shutil.copytree(path, dest, dirs_exist_ok=True)
    else:
        shutil.copy2(path, dest)
    return dest


def is_folder_save(file_name: str) -> bool:
    """romm-shelf uploads folder saves as <folder>.zip; RomM keeps the suffix when it renames them."""
    return file_name.endswith(".zip")


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.romm-shelf-tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class GateClosed(Exception):
    """A gated run may no longer touch local files."""


class Gate:
    """Lets one game's pull touch its local save files only until the game may start.

    The game service answers a game's `Start` when the pull's local work is done, or at its
    deadline, whichever comes first (design.md § The game service). Past the deadline the game
    may already have read its saves, so a download written then would be pushed back over a newer
    save in RomM as if it were local progress. `close()` waits for local work already under way,
    so once it returns nothing more is read or written. RomM's side needs no gate: a download
    fetched with `optimistic=False` and never confirmed leaves the device's baseline unchanged.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reason: str | None = None
        self.committed = False
        """The run's local work all happened."""
        self.settled = threading.Event()
        """Set once nothing more depends on waiting: committed, or closed."""

    @contextmanager
    def hold(self):
        """Local work for the whole run happens inside this, all of it or none."""
        with self._lock:
            if self._reason is not None:
                raise GateClosed(self._reason)
            try:
                yield
            finally:
                self.committed = True
                self.settled.set()

    def close(self, reason: str) -> bool:
        """Stop any local work not yet started. True if the run's local work happened first."""
        with self._lock:
            if self._reason is None and not self.committed:
                self._reason = reason
            self.settled.set()
            return self.committed


class GameRunning(Exception):
    """The step's game is running: its files belong to it until it exits."""

    def __init__(self) -> None:
        super().__init__("skipped: the game is running; its saves sync when it exits")


def plan_marks(roms: dict[int, Rom], rows: Iterable[tuple[int, int]], action: Action) -> list[Step]:
    """Steps that move this device's slot marks on RomM.

    A mark is a RomM write like any other, so it belongs in the plan and is shown by --plan
    before it happens (#12f59c6). `rows` is (rom_id, save row) pairs from slots.marks or
    slots.remarks."""
    steps = []
    for rom_id, save_row in rows:
        reason = "this device's slot mark goes on this save" if action == "track" \
            else "this device's slot mark moves off this save"
        steps.append(Step(action, roms.get(rom_id) or _stub(rom_id), Path(f"romm:save/{save_row}"),
                          reason, save_row=save_row))
    return steps


def run(
    steps: list[Step], client: RommClient, *, device_id: str, layout: RetroDeckLayout, session_id: int | None,
    on_step: Callable[[Step, str | None], None] | None = None, gate: Gate | None = None,
    running: Callable[[], set[int]] | None = None,
) -> tuple[int, int]:
    """Carry out steps. on_step(step, error) is called after each one (error None on success).

    Each step is fetched from RomM, then done locally (files read or written), then sent to RomM.
    Without a gate that happens one step at a time, and a step of a game the game service is
    watching is skipped: `running()` is asked just before the step starts and again just before
    it touches a file. With a gate (that game's own pull), every fetch comes first, then all the
    local work inside the gate, then everything sent: a game's saves are written together or not
    at all, and a failed download writes none of them."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    errors: dict[int, str] = {}
    if gate is None:
        if running is None:
            from romm_shelf.games import running_rom_ids as running

        def check(step: Step) -> None:
            if step.rom.id in running():
                raise GameRunning()

        for i, step in enumerate(steps):
            try:  # one bad file must not stop the rest
                check(step)
                data = _fetch(step, client, device_id, session_id)
                check(step)  # a download can take a while: the game may have started meanwhile
                _send(step, _local(step, data, layout, stamp), client, device_id, session_id)
            except Exception as e:
                errors[i] = str(e)
            _report(step, errors.get(i), on_step)
    else:
        fetched: dict[int, object] = {}
        for i, step in enumerate(steps):
            try:
                fetched[i] = _fetch(step, client, device_id, session_id)
            except Exception as e:
                errors[i] = str(e)
        if errors:
            gate.close(f"not written: {len(errors)} download(s) of this game failed")
        held: dict[int, object] = {}
        try:
            with gate.hold():
                for i, step in enumerate(steps):
                    try:
                        held[i] = _local(step, fetched[i], layout, stamp)
                    except Exception as e:
                        errors[i] = str(e)
        except GateClosed as e:
            for i in range(len(steps)):
                errors.setdefault(i, str(e))
        for i, step in enumerate(steps):
            if i not in errors:
                try:
                    _send(step, held[i], client, device_id, session_id)
                except Exception as e:
                    errors[i] = str(e)
            _report(step, errors.get(i), on_step)
    done, failed = len(steps) - len(errors), len(errors)
    if session_id is not None:
        client.complete_session(session_id, completed=done, failed=failed)
    return done, failed


def _report(step: Step, error: str | None, on_step: Callable[[Step, str | None], None] | None) -> None:
    if error is None:
        logger.info("ok   {}", step.describe())
    else:
        logger.error("FAIL {}: {}", step.describe(), error)
    if on_step:
        on_step(step, error)


def _root_for(path: Path, layout: RetroDeckLayout) -> Path:
    return layout.states if path.is_relative_to(layout.states) else layout.saves


def _fetch(step: Step, client: RommClient, device_id: str, session_id: int | None) -> bytes | None:
    """What a step needs from RomM before it touches anything here."""
    match step.action:
        case "download":
            # optimistic=False: fetching records nothing; only confirm_download sets the baseline.
            return client.download_save(step.op.save_id, device_id=device_id, session_id=session_id)
        case "pull-state":
            return client.download_state(step.server_state.id)
    return None


def _local(step: Step, data: bytes | None, layout: RetroDeckLayout, stamp: str) -> bytes | None:
    """A step's work on this device: write what was fetched, or read what will be sent."""
    match step.action:
        case "upload" | "archive":
            return step.local.content()
        case "download":
            backup(step.path, _root_for(step.path, layout), stamp)
            if is_folder_save(step.op.file_name):
                archive.replace(step.path, data)
            else:
                _write_atomic(step.path, data)
            return data
        case "backup-only":
            backup(step.path, _root_for(step.path, layout), stamp)
            shutil.rmtree(step.path) if step.path.is_dir() else step.path.unlink()
        case "push-state":
            return step.path.read_bytes()
        case "pull-state":
            backup(step.path, _root_for(step.path, layout), stamp)
            _write_atomic(step.path, data)
            # States are compared by time (RomM keeps no hash for them), so a pulled
            # state carries the server's timestamp; otherwise it looks "newer" and
            # the next sync pushes the same bytes back.
            ts = step.server_state.updated_at.timestamp()
            os.utime(step.path, (ts, ts))
        case "flag":
            pass  # surfaced to the user; nothing to execute
    return None


def _send(step: Step, data: bytes | None, client: RommClient, device_id: str, session_id: int | None) -> None:
    """What a step tells RomM once the local work is done: uploads, and confirming downloads."""
    match step.action:
        case "upload" | "archive":
            slot = step.local.slot if step.action == "upload" else None
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / step.local.file_name
                path.write_bytes(data)
                client.upload_save(step.rom.id, path, slot=slot, emulator=step.local.emulator,
                                   device_id=device_id, content_hash=hashlib.md5(data).hexdigest(),
                                   session_id=session_id)
        case "download":
            # The device's baseline: what it now holds. Until this, RomM's record is unchanged.
            client.confirm_download(step.op.save_id, device_id=device_id,
                                    content_hash=hashlib.md5(data).hexdigest())
        case "track" | "untrack":
            # Nothing local: the whole step is RomM's mark of which slot this device is on.
            (client.track_save if step.action == "track" else client.untrack_save)(step.save_row,
                                                                                  device_id=device_id)
        case "push-state":
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / step.path.name  # RomM pairs states on their file name
                path.write_bytes(data)
                if step.server_state:
                    client.replace_state(step.server_state.id, path)
                else:
                    st = client.upload_state(step.rom.id, path, emulator=step.local.emulator)
                    client.set_state_labels(st.id, [*st.labels, STATE_LABEL.format(device_id), *step.labels])
