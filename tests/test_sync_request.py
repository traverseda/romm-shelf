"""One entry point, one request value (#ae25171)."""

from romm_shelf.adapters import load_adapters
from romm_shelf.auth import Session
from romm_shelf.romm import NegotiateResponse
from romm_shelf.service import SyncRequest, request_sync

DEV = "device-1"


class Client:
    """Records every write it is asked for; negotiate answers with no operations."""

    def __init__(self):
        self.payloads, self.writes = [], []

    def save_rows(self, rom_ids, *, device_id):
        return []

    def negotiate(self, payload):
        self.payloads.append(payload)
        return NegotiateResponse(session_id=len(self.payloads), operations=[])

    def complete_session(self, session_id, **kw):
        self.writes.append(("session", session_id, kw))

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
