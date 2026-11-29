"""Read-only contract checks against a real RomM server.

`romm_shelf.service.STATES_BATCH` is 500 because RomM's OpenAPI says `GET /api/states` takes at most
500 `rom_ids`, and `_state_rows` groups the answer by `rom_id` (#be4ae70). That is an assumption about
a server we do not control, so it needs a check that runs against one. Skipped unless both
ROMM_SHELF_TEST_URL and ROMM_SHELF_TEST_TOKEN are set.

Nothing here writes: both calls are GETs, so the designated test ROMs in todo.md stay untouched.

ROMM_SHELF_TEST_URL selects the server, as the rest of this repo's live checks do. The token may come
from ROMM_SHELF_TEST_TOKEN; without it this machine's own `romm-shelf login` is used, so running
these two against azrael is one environment variable.
"""

import os

import pytest

from romm_shelf.romm import RommClient
from romm_shelf.service import STATES_BATCH

pytestmark = pytest.mark.live

URL = os.environ.get("ROMM_SHELF_TEST_URL")
TOKEN = os.environ.get("ROMM_SHELF_TEST_TOKEN")


def _token(url: str) -> str | None:
    """The named token, else this machine's stored login for that server."""
    if TOKEN:
        return TOKEN
    from romm_shelf.auth import load_session
    from romm_shelf.config import Settings

    try:
        session = load_session(Settings(url=url))
    except (SystemExit, OSError):
        return None
    return session.token


@pytest.fixture()
def client():
    if not URL:
        pytest.skip("set ROMM_SHELF_TEST_URL to run this")
    token = _token(URL)
    if not token:
        pytest.skip(f"no token for {URL}: set ROMM_SHELF_TEST_TOKEN or run `romm-shelf login`")
    return RommClient(URL, token)


@pytest.fixture()
def rom_ids(client):
    return [r.id for r in client.roms()]


def test_a_full_batch_of_rom_ids_is_accepted(client, rom_ids):
    """The whole width of one batch goes over the wire in one request and the server answers."""
    ids = rom_ids[:STATES_BATCH]
    assert len(ids) == STATES_BATCH, f"this server has only {len(rom_ids)} ROMs; widen the fixture"
    rows = client.states_for(ids)
    stray = [s.rom_id for s in rows if s.rom_id not in ids]
    assert not stray, f"RomM returned states for ROMs it was not asked about: {stray[:5]}"


def test_bulk_and_single_calls_agree(client, rom_ids):
    """What one game's lookup finds, the bulk call must find too: that is the swap #be4ae70 made."""
    checked = 0
    for rid in rom_ids[:25]:
        one = client.states(rid)
        many = [s for s in client.states_for([rid]) if s.rom_id == rid]
        assert [(s.file_name, s.size) for s in one] == [(s.file_name, s.size) for s in many], rid
        checked += 1
    assert checked == 25
