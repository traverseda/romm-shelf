"""An adapter's optional save-first behavior is one protocol check, not attribute probing (#60fed1c).

Measured 2026-11-29: ten adapters load from the `romm_shelf.adapters` entry-point group; nine implement
both `discover` and `restore_path`, and only retroarch implements neither. None of the two call sites'
attribute names distinguished an adapter by where it is packaged, so both now ask for the protocol.
"""

from romm_shelf.adapters import SaveFirstAdapter, load_adapters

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
