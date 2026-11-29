"""The game service: a game asks romm-shelf over D-Bus to sync its saves (design.md § The game service).

`Start(path, pid)` is called just before a game runs. It pulls that game's saves, answers, and
watches `pid`; once that process and everything it started have exited, the saves are pushed.
The game waits only as long as `Settings.start_deadline`: a pull whose files aren't written by
then writes nothing (execute.Gate), and the game starts with this device's saves.

What is being watched lives only in memory (design.md § Governing rule): a restart loses a
push, and the background sync makes it up later.
"""

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from jeepney import DBusAddress, HeaderFields, MatchRule, MessageFlag, MessageType, new_error, \
    new_method_call, new_method_return
from jeepney.bus_messages import message_bus
from jeepney.io.threading import DBusRouter, open_dbus_connection
from loguru import logger

from romm_shelf import proctree
from romm_shelf.execute import Gate
from romm_shelf.romm import Rom

BUS_NAME = "io.github.traverseda.RommShelf"
OBJECT_PATH = "/io/github/traverseda/RommShelf"
INTERFACE = "io.github.traverseda.RommShelf.Games1"
ADDRESS = DBusAddress(OBJECT_PATH, bus_name=BUS_NAME, interface=INTERFACE)

SYNCED, UNMATCHED, OFFLINE, RUNNING = "synced", "unmatched", "offline", "running"

INTROSPECTION = f"""<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node>
  <interface name="{INTERFACE}">
    <method name="Start">
      <arg name="path" type="s" direction="in"/>
      <arg name="pid" type="u" direction="in"/>
      <arg name="status" type="s" direction="out"/>
      <arg name="rom_id" type="x" direction="out"/>
    </method>
    <method name="Running">
      <arg name="games" type="a(sxu)" direction="out"/>
    </method>
  </interface>
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg name="xml" type="s" direction="out"/></method>
  </interface>
  <interface name="org.freedesktop.DBus.Peer">
    <method name="Ping"/>
  </interface>
</node>
"""


class InvalidPid(ValueError):
    """The pid isn't the caller's own process or one of its ancestors."""


def check_pid(pid: int, caller_pid: int, caller_uid: int, proc=proctree.PROC) -> int:
    """`pid`'s start time, if it may be watched for this caller: the same user, and the caller or
    an ancestor of it. A pid from another pid namespace is either missing or unrelated here."""
    if caller_uid != os.getuid():
        raise InvalidPid(f"caller runs as uid {caller_uid}, not {os.getuid()}")
    start = proctree.start_time(pid, proc)
    if start is None:
        raise InvalidPid(f"no process {pid}")
    try:
        owner = (proc / str(pid)).stat().st_uid
    except OSError as e:
        raise InvalidPid(f"process {pid}: {e}") from e
    if owner != caller_uid:
        raise InvalidPid(f"process {pid} belongs to uid {owner}")
    if not proctree.is_ancestor(pid, caller_pid, proc):
        raise InvalidPid(f"process {pid} is not the caller ({caller_pid}) or one of its parents")
    return start


@dataclass(eq=False)
class Game:
    path: str
    pid: int
    start: int
    rom: Rom | None = None
    watched: bool = False
    """Its saves are pushed once it has exited: it matched a RomM ROM and isn't a second copy."""
    pulled: threading.Event = field(default_factory=threading.Event)
    """The pull is over, including what it still sent to RomM after the game started."""

    @property
    def rom_id(self) -> int:
        return self.rom.id if self.rom is not None else 0

    def alive(self, proc=proctree.PROC) -> bool:
        return proctree.alive(self.pid, self.start, proc)


class GameService:
    """Start and Running, without D-Bus: the bus side is `serve`.

    resolve(path) is the RomM ROM for a game file, or None if it isn't one (it may raise, e.g.
    offline). pull(rom, gate) pulls one game's saves through the gate; push(rom) pushes them.
    """

    def __init__(self, resolve: Callable[[str], Rom | None], pull: Callable[[Rom, Gate], object],
                 push: Callable[[Rom], object], deadline: float, proc=proctree.PROC, poll: float = 0.2):
        self.resolve, self.pull, self.push = resolve, pull, push
        self.deadline = deadline
        self.proc = proc
        self.poll = poll
        self._lock = threading.Lock()
        self._games: list[Game] = []

    def running(self) -> list[tuple[str, int, int]]:
        with self._lock:
            return [(g.path, g.rom_id, g.pid) for g in self._games if g.watched and g.alive(self.proc)]

    def _twin(self, game: Game, same: Callable[[Game], bool]) -> Game | None:
        """Another live game this one would be a second copy of. Call with the lock held."""
        return next((g for g in self._games if g is not game and same(g) and g.alive(self.proc)), None)

    def start(self, path: str, pid: int, caller_pid: int, caller_uid: int) -> tuple[str, int]:
        start = check_pid(pid, caller_pid, caller_uid, self.proc)
        game = Game(path, pid, start)
        with self._lock:
            # Steam can start a shortcut twice in quick succession: the second one is told to exit.
            if twin := self._twin(game, lambda g: g.path == path):
                logger.info("game service: {} is already running (pid {})", path, twin.pid)
                return RUNNING, twin.rom_id
            self._games.append(game)
        gate = Gate()
        outcome: dict[str, str] = {}
        threading.Thread(target=self._prepare, args=(game, gate, outcome),
                         name=f"romm-shelf-start-{pid}", daemon=True).start()
        gate.settled.wait(self.deadline)
        committed = gate.close("not written: the game may have started")
        status = outcome.get("status") or (SYNCED if committed else OFFLINE)
        logger.info("game service: Start {} (pid {}): {}{}", path, pid, status,
                    f", ROM {game.rom_id}" if game.rom_id else "")
        return status, game.rom_id

    def _prepare(self, game: Game, gate: Gate, outcome: dict[str, str]) -> None:
        """Find the ROM, start watching, pull its saves. Runs on past the deadline: what's left of
        the pull then only talks to RomM, and the push waits for it."""
        try:
            rom = self.resolve(game.path)
            if rom is None:
                outcome["status"] = UNMATCHED
                return
            with self._lock:
                game.rom = rom
                if twin := self._twin(game, lambda g: g.rom is not None and g.rom.id == rom.id):
                    logger.info("game service: ROM {} is already running (pid {})", rom.id, twin.pid)
                    outcome["status"] = RUNNING
                    return
                game.watched = True
            # The game runs as `pid` (AppRun execs it), so its children are seen while their parents live.
            threading.Thread(target=self._watch, args=(game,), name=f"romm-shelf-watch-{game.pid}",
                             daemon=True).start()
            self.pull(rom, gate)
        except Exception as e:  # offline, RomM down: the game starts with the saves it has
            logger.warning("game service: pulling saves for {}: {}", game.path, e)
        finally:
            gate.close("not written: the pull ended without writing")
            game.pulled.set()
            if not game.watched:  # nothing to push: forget it now, so it's never anyone's twin
                with self._lock:
                    self._games.remove(game)

    def _watch(self, game: Game) -> None:
        proctree.wait(game.pid, poll=self.poll, proc=self.proc, start=game.start)
        game.pulled.wait()
        with self._lock:
            self._games.remove(game)
        try:
            self.push(game.rom)
        except Exception as e:  # offline: the background sync pushes it later
            logger.warning("game service: pushing saves of ROM {}: {}", game.rom_id, e)


# The bus side.

def _children(path: str) -> list[str]:
    """Child node names of `path` on the way to OBJECT_PATH, for Introspect on a parent."""
    if path == "/":
        return [OBJECT_PATH.split("/")[1]]
    if OBJECT_PATH.startswith(path + "/"):
        return [OBJECT_PATH[len(path) + 1:].split("/")[0]]
    return []


def _handle(router: DBusRouter, service: GameService, msg) -> None:
    fields = msg.header.fields
    path, interface, member = (fields.get(HeaderFields.path), fields.get(HeaderFields.interface),
                               fields.get(HeaderFields.member))
    signature = fields.get(HeaderFields.signature, "")
    try:
        if interface in ("org.freedesktop.DBus.Introspectable", None) and member == "Introspect":
            xml = INTROSPECTION if path == OBJECT_PATH else (
                "<node>" + "".join(f'<node name="{c}"/>' for c in _children(path)) + "</node>")
            reply = new_method_return(msg, "s", (xml,))
        elif interface in ("org.freedesktop.DBus.Peer", None) and member == "Ping":
            reply = new_method_return(msg)
        elif path != OBJECT_PATH:
            reply = new_error(msg, "org.freedesktop.DBus.Error.UnknownObject", "s", (f"no object {path}",))
        elif interface in (INTERFACE, None) and member == "Start":
            if signature != "su":
                raise InvalidPid(f"Start takes (su), not ({signature})")
            game_path, pid = msg.body
            creds = router.send_and_get_reply(
                message_bus.GetConnectionCredentials(fields[HeaderFields.sender]), timeout=5).body[0]
            status, rom_id = service.start(game_path, pid, creds["ProcessID"][1], creds["UnixUserID"][1])
            reply = new_method_return(msg, "sx", (status, rom_id))
        elif interface in (INTERFACE, None) and member == "Running":
            reply = new_method_return(msg, "a(sxu)", (service.running(),))
        else:
            reply = new_error(msg, "org.freedesktop.DBus.Error.UnknownMethod", "s",
                              (f"no method {interface}.{member}",))
    except InvalidPid as e:
        reply = new_error(msg, "org.freedesktop.DBus.Error.InvalidArgs", "s", (str(e),))
    except Exception as e:
        logger.exception("game service: {}", member)
        reply = new_error(msg, "org.freedesktop.DBus.Error.Failed", "s", (str(e),))
    if not msg.header.flags & MessageFlag.no_reply_expected:
        router.send(reply)


_here: GameService | None = None
"""The game service, when this process is the one that owns BUS_NAME."""


def serve(service: GameService, bus: str = "SESSION", ready: threading.Event | None = None) -> threading.Thread:
    """Own BUS_NAME and answer calls, in a daemon thread. Each call gets its own thread: Start
    waits for a pull, and another game's call mustn't queue behind it."""

    def loop():
        try:
            conn = open_dbus_connection(bus=bus)
        except Exception as e:
            logger.warning("no session bus, the game service is off: {}", e)
            return
        with DBusRouter(conn) as router, router.filter(MatchRule(type="method_call"), bufsize=64) as calls:
            # DO_NOT_QUEUE: a second `serve` gives up instead of waiting to take over.
            owned = router.send_and_get_reply(message_bus.RequestName(BUS_NAME, 4), timeout=5).body[0]
            if owned not in (1, 4):  # primary owner, or already it
                logger.warning("{} is owned by another process: the game service is off here", BUS_NAME)
                return
            logger.info("game service on the session bus as {}", BUS_NAME)
            global _here
            _here = service
            if ready is not None:
                ready.set()
            while True:
                msg = calls.get()
                if msg.header.message_type != MessageType.method_call:
                    continue
                threading.Thread(target=_handle, args=(router, service, msg), daemon=True).start()

    t = threading.Thread(target=loop, name="romm-shelf-games", daemon=True)
    t.start()
    return t


START_BACKSTOP = 30.0
"""How long a `start` call waits at most. The service answers within its own deadline; this only
keeps a hung service from holding a game back forever."""


def start(path: str, pid: int, bus: str = "SESSION") -> tuple[str, int] | None:
    """Call Start(path, pid), as `AppRun` does: (status, rom_id), or None if the service couldn't be
    reached or refused. Starts the service if it isn't running (D-Bus activation)."""
    from jeepney.io.blocking import open_dbus_connection as open_blocking

    try:
        with open_blocking(bus=bus) as conn:
            reply = conn.send_and_get_reply(new_method_call(ADDRESS, "Start", "su", (path, pid)),
                                            timeout=START_BACKSTOP)
    except Exception as e:
        logger.warning("game service unreachable: {}", e)
        return None
    if reply.header.message_type == MessageType.error:
        logger.warning("game service: {}: {}", reply.header.fields.get(HeaderFields.error_name),
                       reply.body[0] if reply.body else "")
        return None
    status, rom_id = reply.body
    return status, rom_id


def running_rom_ids(bus: str = "SESSION") -> set[int]:
    """ROMs of the games being watched now: what no other sync may touch (design.md § The game
    service). Asked of the service directly in its own process, over the bus elsewhere."""
    if _here is not None:
        return {rom_id for _, rom_id, _ in _here.running()}
    return {rom_id for _, rom_id, _ in running_games(bus) or []}


def running_games(bus: str = "SESSION") -> list[tuple[str, int, int]] | None:
    """The game service's Running(), or None if it isn't running. Never starts the service."""
    from jeepney.io.blocking import open_dbus_connection as open_blocking

    try:
        with open_blocking(bus=bus) as conn:
            msg = new_method_call(ADDRESS, "Running")
            msg.header.flags |= MessageFlag.no_auto_start
            reply = conn.send_and_get_reply(msg, timeout=2)
    except Exception:
        return None
    if reply.header.message_type == MessageType.error:
        return None
    return [tuple(g) for g in reply.body[0]]
