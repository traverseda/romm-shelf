"""An adapter's optional save-first behavior is one protocol check, not attribute probing (#60fed1c).

Measured 2026-11-29: ten adapters load from the `romm_shelf.adapters` entry-point group; nine implement
both `discover` and `restore_path`, and only retroarch implements neither. None of the two call sites'
attribute names distinguished an adapter by where it is packaged, so both now ask for the protocol.
"""

import romm_shelf.adapters as adapters
from romm_shelf.adapters import ENTRY_POINT_GROUP, SaveFirstAdapter, load_adapters

SAVE_FIRST = {"azahar", "cemu", "dolphin", "eden", "native", "pcsx2", "ppsspp", "proton", "rpcs3"}


def test_save_first_conformance_matches_the_installed_adapters():
    conforming, plain = set(), set()
    for adapter in load_adapters():
        both = hasattr(adapter, "discover") and hasattr(adapter, "restore_path")
        assert isinstance(adapter, SaveFirstAdapter) == both, type(adapter).__name__
        (conforming if both else plain).add(adapter.name)
    assert conforming == SAVE_FIRST
    # A save or state of an uninstalled game needs both halves; today no adapter has just one.
    assert plain == {"retroarch"}


def test_a_half_written_adapter_is_excluded_rather_than_crashing():
    """`discover` without `restore_path`: attribute probes would call it and fail, the protocol will not."""

    class OnlyRestorePath:
        name = "half"
        emulator = "half"

        def saves_for(self, rom, layout):
            return []

        def target_path(self, rom, layout, kind, file_name, slot=None):
            return None

        def restore_path(self, rom, layout, reader, slot):
            return None

    adapter = OnlyRestorePath()
    assert hasattr(adapter, "restore_path")  # what the old gate in service.py looked at
    assert not isinstance(adapter, SaveFirstAdapter)


def test_a_stub_registered_in_the_entry_point_group_joins_the_same_list(monkeypatch):
    """A third-party distribution joins without core knowing its name (#60fed1c).

    `rpcs3` already proves this in an installed environment: it is not one of the four packages under
    `src/`, it arrives from `romm_shelf_rpcs3` through the same group. This test proves the same for an
    adapter nothing is installed to match, so the joining path stays a contract and not a list that
    happens to work while every adapter ships with core.
    """

    class StubAdapter:
        name = "stub-from-another-distribution"
        emulator = "stub"

        def saves_for(self, rom, layout):
            return []

        def target_path(self, rom, layout, kind, file_name, slot=None):
            return None

    class StubEntryPoint:
        name = StubAdapter.name
        value = "romm_shelf_stub:StubAdapter"

        def load(self):
            return StubAdapter

    before = {adapter.name for adapter in load_adapters()}
    real_entry_points = adapters.entry_points

    def entry_points_with_stub(*, group):
        found = list(real_entry_points(group=group))
        if group == ENTRY_POINT_GROUP:
            found.append(StubEntryPoint())
        return found

    monkeypatch.setattr(adapters, "entry_points", entry_points_with_stub)
    loaded = load_adapters()
    stubs = [adapter for adapter in loaded if adapter.name == StubAdapter.name]

    assert len(stubs) == 1, f"{StubAdapter.name} was not loaded from the group"
    assert isinstance(stubs[0], StubAdapter), "load_adapters must build the class the entry point names"
    # One new registration adds one adapter and moves nothing else.
    assert {adapter.name for adapter in loaded} == before | {StubAdapter.name}
    # Core decides by protocol, not by which package a class came from: the stub offers neither
    # `discover` nor `restore_path`, so it is excluded from save-first work like retroarch is.
    assert not isinstance(stubs[0], SaveFirstAdapter)
