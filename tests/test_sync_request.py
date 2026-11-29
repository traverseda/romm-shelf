"""One entry point, one request value (#ae25171)."""

import ast
import pathlib
from datetime import UTC, datetime

from romm_shelf.adapters import load_adapters
from romm_shelf.auth import Session
from romm_shelf.romm import NegotiateResponse, ServerState
from romm_shelf.service import SyncRequest, SyncService, request_sync

DEV = "device-1"


class Client:
    """Records every write it is asked for; negotiate answers with no operations."""

    def __init__(self):
        self.payloads, self.writes, self.state_calls = [], [], []

    def save_rows(self, rom_ids, *, device_id):
        return []

    def negotiate(self, payload):
        self.payloads.append(payload)
        return NegotiateResponse(session_id=len(self.payloads), operations=[])

    def complete_session(self, session_id, **kw):
        self.writes.append(("session", session_id, kw))

    def states_for(self, rom_ids):
        self.state_calls.append(list(rom_ids))
        return []

    def states(self, rom_id):
        return []


def _sync(client, layout, remote, request):
    return request_sync(Session(url="http://romm", token="t", device_id=DEV), client, layout,
                        load_adapters(), request, remote=remote)


def test_a_plan_request_sends_the_scope_and_writes_nothing(layout, remote):
    client = Client()
    result = _sync(client, layout, remote, SyncRequest([1006], "a test", mode="plan"))
    assert result.steps == [] and result.failed == 0
    assert [p.rom_ids for p in client.payloads] == [[1006]]  # scope is what negotiate is given
    assert all(w[0] == "session" for w in client.writes)  # a plan closes its session and does no more


def test_the_same_scope_in_both_modes_negotiates_the_same_roms(layout, remote):
    planned, applied = Client(), Client()
    for client, mode in ((planned, "plan"), (applied, "apply")):
        _sync(client, layout, remote, SyncRequest([1006, 500], "a test", mode=mode))
    assert [p.rom_ids for p in planned.payloads] == [[500, 1006]]
    assert [p.rom_ids for p in applied.payloads] == [[500, 1006]]


def test_an_empty_scope_covers_the_whole_device(layout, remote):
    client = Client()
    _sync(client, layout, remote, SyncRequest(None, "a test", mode="plan"))
    assert [p.rom_ids for p in client.payloads] == [[500, 1006, 1390]]


def test_a_plan_does_not_touch_the_launch_index(monkeypatch, layout, remote):
    """The badges plan constantly; a poll must not write the cache (#4671773 keeps that true)."""
    from romm_shelf import service

    def no_write(matched):
        raise AssertionError("a plan may not remember matches")

    monkeypatch.setattr(service, "remember", no_write)
    client = Client()
    _sync(client, layout, remote, SyncRequest(None, "a test", mode="plan"))  # must not raise
    assert [p.rom_ids for p in client.payloads] == [[500, 1006, 1390]]


def test_running_a_sync_remembers_the_matches(monkeypatch, layout, remote):
    """The apply path still writes it: that is what makes the next offline launch work."""
    from romm_shelf import service

    seen = []
    monkeypatch.setattr(service, "remember", lambda matched: seen.append(len(matched)))
    _sync(Client(), layout, remote, SyncRequest(None, "a test"))
    assert seen == [3]  # Wizardry, From Below, Mega Man Legends


def test_states_are_asked_for_in_one_request_not_one_per_game(layout, remote):
    """Two local states, one call (#be4ae70)."""
    client = Client()
    _sync(client, layout, remote, SyncRequest(None, "a test", mode="plan"))
    assert len(client.state_calls) == 1
    assert 1390 in client.state_calls[0]  # from_below has the .state.auto and .state3 files


def test_state_rows_group_by_rom_and_batch_at_500(layout):
    """RomM takes at most 500 rom_ids, so 601 ROMs cost two requests (#be4ae70)."""
    class Rows:
        def __init__(self): self.calls = []
        def states_for(self, ids):
            self.calls.append(list(ids))
            return [ServerState(id=n + 1, rom_id=n, file_name="s.state", emulator="retroarch",
                                updated_at=datetime(2026, 11, 29, tzinfo=UTC), file_size_bytes=5)
                    for n in ids[:2]]

    rows_client = Rows()
    service = SyncService(Session(url="http://romm", token="t", device_id=DEV), rows_client, layout,
                          load_adapters())
    got = service._state_rows(set(range(1, 602)))
    assert [len(c) for c in rows_client.calls] == [500, 101]
    assert len(got) == 601 and got[7] == [] and got[1][0].file_name == "s.state"


def _source_files():
    import romm_shelf

    return sorted(pathlib.Path(romm_shelf.__file__).parent.glob("*.py"))


def test_only_the_entry_point_builds_the_engine():
    """A trigger must ask through `request_sync`, never construct the pipeline itself (#441da1a).

    Measured 2026-11-29: one construction in src, inside request_sync (service.py:104), and eleven
    call sites across cli.py, server.py and service.py. Before this, each path carried its own
    keyword combination, so a fix in one did not reach the others.
    """
    offenders = [p.name for p in _source_files()
                 if p.name != "service.py" and "SyncService(" in p.read_text()]
    assert not offenders, offenders


def test_every_request_says_who_asked_for_the_sync():
    """`SyncRequest.reason` has a default; no caller may lean on it (#441da1a).

    The reason is what lands in the log line, so "asked for" in the record means someone added a
    trigger without naming it. Every SyncRequest in src passes scope and reason as its first two
    arguments; the check accepts that form or `reason=`.
    """
    unlabelled = []
    for path in _source_files():
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "SyncRequest"):
                continue
            named = any(k.arg == "reason" for k in node.keywords)
            positional = len(node.args) >= 2
            if not (named or positional):
                unlabelled.append(f"{path.name}:{node.lineno}")
    assert not unlabelled, unlabelled
