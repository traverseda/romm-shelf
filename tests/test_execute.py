import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from romm_shelf.adapters import load_adapters
from romm_shelf.execute import BACKUP_DIR, STATE_LABEL, Gate, backup, plan_saves, plan_states, run
from romm_shelf.library import match, scan_local
from romm_shelf.romm import NegotiateResponse, ServerState
from romm_shelf.sync import inventory


def _setup(layout, remote):
    m = match(scan_local(layout.roms), remote)
    adapters = load_adapters()
    inv = inventory(m.matched, adapters, layout)
    return inv, {r.id: l for l, r in m.matched}, {a.emulator: a for a in adapters}


def _op(action, rom_id, file_name, save_id=None, slot="battery"):
    return {"action": action, "rom_id": rom_id, "save_id": save_id, "file_name": file_name,
            "slot": slot, "emulator": "retroarch", "reason": "test"}


def _resp(*ops):
    return NegotiateResponse.model_validate({"session_id": 7, "operations": list(ops)})


WIZ = "Wizardry - The Knight of Diamonds.srm"


def test_plan_maps_operations(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    steps = plan_saves(_resp(_op("upload", 1006, WIZ), _op("no_op", 500, "Mega Man Legends.srm"),
                             _op("download", 1390, "from_below [2026-10-26_15-09-31].srm", save_id=3)),
                       inv, locals_, adapters, layout)
    assert [s.action for s in steps] == ["upload", "download"]
    # No local copy yet: the adapter names the file after the ROM, not after RomM's stored name.
    assert steps[1].path == layout.saves / "nes" / "from_below_2020_09_16_v_1_0_0.srm"


def test_server_renamed_save_still_pairs_with_local(layout, remote):
    """RomM stores uploads as "Name [timestamp].srm"; the local file must still be the one replaced."""
    inv, locals_, adapters = _setup(layout, remote)
    [step] = plan_saves(_resp(_op("download", 1006, "Wizardry - The Knight of Diamonds [2026-10-26_15-09-31].srm",
                                  save_id=2)), inv, locals_, adapters, layout)
    assert step.path == layout.saves / "nes" / WIZ


def test_conflict_keeps_both(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    [step] = plan_saves(_resp(_op("conflict", 1006, WIZ, save_id=9)), inv, locals_, adapters, layout)
    assert step.action == "archive"


class FakeClient:
    def __init__(self, content=b"from server"):
        self.calls, self.content = [], content

    def download_save(self, save_id, **kw):
        self.calls.append(("download", save_id))
        return self.content

    def confirm_download(self, save_id, **kw):
        self.calls.append(("confirm", save_id, kw["content_hash"]))

    def complete_session(self, session_id, **kw):
        self.calls.append(("complete", session_id, kw))


def test_download_backs_up_then_replaces(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    target = layout.saves / "nes" / WIZ
    before = target.read_bytes()
    steps = plan_saves(_resp(_op("download", 1006, WIZ, save_id=9)), inv, locals_, adapters, layout)
    client = FakeClient()
    assert run(steps, client, device_id="d", layout=layout, session_id=7) == (1, 0)
    assert target.read_bytes() == b"from server"
    [backed_up] = (layout.saves / BACKUP_DIR).rglob(WIZ)
    assert backed_up.read_bytes() == before
    assert backed_up.relative_to(layout.saves / BACKUP_DIR).parts[1:] == ("nes", WIZ)
    assert client.calls[-1] == ("complete", 7, {"completed": 1, "failed": 0})


def test_backup_keeps_a_path_that_is_outside_the_layout(layout, tmp_path):
    outside = tmp_path / "data/romm-shelf/overlays/win/Test Game/upper/qbj3/ironwail.cfg"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"old")
    backed_up = backup(outside, layout.saves, "stamp")
    assert backed_up.read_bytes() == b"old"
    # The whole absolute path, below `external/`: pytest's tmp_path is under /tmp here and
    # under /home on a GitHub runner, so compare against the real path, not a fixed prefix.
    assert backed_up.relative_to(layout.saves / BACKUP_DIR / "stamp") == Path("external", *outside.parts[1:])
    assert backed_up.name == "ironwail.cfg"


def _state(id, labels, updated_at, file_name="from_below_2020_09_16_v_1_0_0.state.auto"):
    return ServerState(id=id, rom_id=1390, file_name=file_name, emulator="retroarch",
                       updated_at=updated_at, file_size_bytes=5, labels=labels)


def test_states_push_when_missing_and_flag_newer_foreign(layout, remote):
    inv, _, _ = _setup(layout, remote)
    future = datetime.now(UTC) + timedelta(days=1)
    steps = plan_states(inv, {1390: [_state(1, ["romm-shelf:device:other"], future)]}, "me")
    actions = sorted((s.action, s.path.name) for s in steps)
    assert ("flag", "from_below_2020_09_16_v_1_0_0.state.auto") in actions
    assert ("push-state", "from_below_2020_09_16_v_1_0_0.state.auto") in actions


def test_states_pull_newest_when_none_local(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    now = datetime.now(UTC)
    server = {1006: [_state(1, [], now - timedelta(days=2), "Wizardry [2026-10-24].state.auto"),
                     _state(2, [], now, "Wizardry [2026-10-26].state.auto")]}
    roms = {r.id: r for r in remote}
    steps = plan_states(inv, server, "me", missing={1006: locals_[1006]}, roms=roms,
                        adapters=adapters, layout=layout)
    [step] = [s for s in steps if s.action == "pull-state"]
    assert (step.action, step.server_state.id) == ("pull-state", 2)
    # Named after the ROM so RetroArch's savestate_auto_load finds it.
    assert step.path == layout.states / "nes" / "Wizardry - The Knight of Diamonds.state.auto"


def test_pulled_state_is_not_pushed_back(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    then = datetime(2026, 10, 20, tzinfo=UTC)
    theirs = _state(5, [STATE_LABEL.format("me")], then, "Wizardry [2026-10-20].state.auto")
    roms = {r.id: r for r in remote}
    [pull] = [s for s in plan_states(inv, {1006: [theirs]}, "me", missing={1006: locals_[1006]}, roms=roms,
                                     adapters=adapters, layout=layout) if s.action == "pull-state"]

    class Client(FakeClient):
        def download_state(self, state_id):
            return b"state bytes"

    run([pull], Client(), device_id="me", layout=layout, session_id=None)
    # Now local; the next plan must see our server copy as current, not push it again.
    theirs = theirs.model_copy(update={"file_name": pull.path.name})
    inv, _, _ = _setup(layout, remote)
    assert [s for s in plan_states(inv, {1006: [theirs]}, "me") if s.rom.id == 1006] == []


def test_states_skip_when_our_copy_is_current(layout, remote):
    inv, _, _ = _setup(layout, remote)
    future = datetime.now(UTC) + timedelta(days=1)
    server = {1390: [_state(1, [STATE_LABEL.format("me")], future),
                     _state(2, [STATE_LABEL.format("me")], future, "from_below_2020_09_16_v_1_0_0.state3")]}
    assert plan_states(inv, server, "me") == []


def test_run_reports_each_step(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    steps = plan_saves(_resp(_op("download", 1006, WIZ, save_id=9), _op("upload", 1006, WIZ)),
                       inv, locals_, adapters, layout)

    class Client(FakeClient):
        def upload_save(self, *a, **kw):
            raise RuntimeError("server said no")

    seen = []
    assert run(steps, Client(), device_id="d", layout=layout, session_id=7,
               on_step=lambda s, err: seen.append((s.action, err))) == (1, 1)
    assert seen == [("download", None), ("upload", "server said no")]


# A gated run: one game's pull before it starts (design.md § The game service).

FROM_BELOW = "from_below [2026-10-26_15-09-31].srm"


class FailingClient(FakeClient):
    def download_save(self, save_id, **kw):
        if save_id == 4:
            raise ConnectionError("RomM went away")
        return super().download_save(save_id, **kw)


def _two_downloads(layout, remote):
    inv, locals_, adapters = _setup(layout, remote)
    return plan_saves(_resp(_op("download", 1006, WIZ, save_id=3), _op("download", 1390, FROM_BELOW, save_id=4)),
                      inv, locals_, adapters, layout)


def _save_files(layout):
    return {p: p.read_bytes() for p in layout.saves.rglob("*") if p.is_file()}


def test_gated_run_writes_everything_then_confirms(layout, remote):
    steps = _two_downloads(layout, remote)
    client, gate = FakeClient(), Gate()
    assert run(steps, client, device_id="d", layout=layout, session_id=7, gate=gate) == (2, 0)
    assert gate.committed and gate.settled.is_set()
    assert all(s.path.read_bytes() == b"from server" for s in steps)
    kinds = [c[0] for c in client.calls]
    # Both fetched before anything was written, both confirmed after.
    assert kinds == ["download", "download", "confirm", "confirm", "complete"]


def test_gated_run_with_a_failed_download_writes_nothing_and_confirms_nothing(layout, remote):
    steps = _two_downloads(layout, remote)
    before = _save_files(layout)
    client, gate = FailingClient(), Gate()
    assert run(steps, client, device_id="d", layout=layout, session_id=7, gate=gate) == (0, 2)
    assert _save_files(layout) == before  # not even the download that worked, nor a backup
    assert not gate.committed and gate.settled.is_set()
    assert not [c for c in client.calls if c[0] == "confirm"]
    assert client.calls[-1] == ("complete", 7, {"completed": 0, "failed": 2})


def test_gate_closed_before_the_local_work_writes_nothing(layout, remote):
    """The deadline passed while RomM was still answering: the game may already have read its saves."""
    steps = _two_downloads(layout, remote)
    before = _save_files(layout)
    gate = Gate()
    assert gate.close("not written: the game may have started") is False
    errors = []
    client = FakeClient()
    assert run(steps, client, device_id="d", layout=layout, session_id=7, gate=gate,
               on_step=lambda s, e: errors.append(e)) == (0, 2)
    assert _save_files(layout) == before
    assert errors == ["not written: the game may have started"] * 2
    assert not [c for c in client.calls if c[0] == "confirm"]


def test_closing_a_gate_after_its_writes_reports_them_written(layout, remote):
    steps = _two_downloads(layout, remote)
    gate = Gate()
    run(steps, FakeClient(), device_id="d", layout=layout, session_id=7, gate=gate)
    assert gate.close("too late") is True


def test_gate_close_waits_for_local_work_under_way():
    gate, inside, release = Gate(), threading.Event(), threading.Event()

    def work():
        with gate.hold():
            inside.set()
            release.wait(5)

    t = threading.Thread(target=work)
    t.start()
    inside.wait(5)
    closed = []
    closer = threading.Thread(target=lambda: closed.append(gate.close("deadline")))
    closer.start()
    closer.join(0.2)
    assert closer.is_alive()  # still writing: close() doesn't return over it
    release.set()
    closer.join(5)
    t.join(5)
    assert closed == [True]


# Any other sync leaves a running game's files alone (design.md § The game service).

def test_a_running_games_steps_are_skipped(layout, remote):
    steps = _two_downloads(layout, remote)
    before = _save_files(layout)
    client, errors = FakeClient(), {}
    done = run(steps, client, device_id="d", layout=layout, session_id=7, running=lambda: {1006},
               on_step=lambda s, e: errors.__setitem__(s.rom.id, e))
    assert done == (1, 1)
    assert "game is running" in errors[1006] and errors[1390] is None
    assert ("download", 3) not in client.calls  # not even fetched
    wiz = layout.saves / "nes" / WIZ
    assert wiz.read_bytes() == before[wiz]


def test_a_game_that_starts_during_the_download_is_not_written(layout, remote):
    steps = _two_downloads(layout, remote)[:1]
    before = _save_files(layout)
    running = set()

    class StartsMidDownload(FakeClient):
        def download_save(self, save_id, **kw):
            running.add(1006)  # the player launched it while this was downloading
            return super().download_save(save_id, **kw)

    client = StartsMidDownload()
    assert run(steps, client, device_id="d", layout=layout, session_id=7, running=lambda: running) == (0, 1)
    assert _save_files(layout) == before
    assert not [c for c in client.calls if c[0] == "confirm"]


def test_the_games_own_pull_is_not_skipped(layout, remote):
    """The gated pull at Start runs while its game is registered: the gate guards it instead."""
    steps = _two_downloads(layout, remote)
    assert run(steps, FakeClient(), device_id="d", layout=layout, session_id=7, gate=Gate(),
               running=lambda: {1006, 1390}) == (2, 0)
