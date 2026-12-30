"""`synth-code rex block-host`: the one program behind every Synth Code block of a Rex server.

Rex 1.1 can draw a block without a terminal. `synth_code_blocks.lua` is that block: it puts lines on the screen and
passes keys on. This program decides what the lines are and what a key does, with the same pane that a terminal
panel runs, so both show and do the same. Each line on stdin and stdout is one JSON object.

A block may show a panel only when the panel's own receipt names that block, so nobody can point one at a session
by writing its folder into a block's options.
"""
from __future__ import annotations

import curses
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic
from typing import IO, TYPE_CHECKING, Final, TypeAlias, assert_never

from .block_session import call_block, read_block
from .blocks import METHODS, Block, BlockId, BlockRefused, EventName, MethodName, changes, describe, event_payload
from .cells import clean_line
from .client import Client
from .labels import refusal_words
from .limits import LIMITS
from .surface_graph import ActorKind
from .ui_worker import UiWorker

if TYPE_CHECKING:
    from .companion.rex_pane import Loop, Piece
    from .companion.state import Session
    from .rex_layers import RexLayerClient

__all__ = ["BLOCK_CREATOR", "BLOCK_FLAVOR", "HOST_SCHEMA", "REX_METHODS", "HostRefused", "contract", "drawn_by_all", "options",
           "rendered_blocks", "serve"]

HOST_SCHEMA: Final = "synth-code.rex-blocks.v1"
BLOCK_CREATOR: Final = "ai.usesynth.code"
BLOCK_FLAVOR: Final = BLOCK_CREATOR + ".panel"
# The first versions that draw a block of another maker, by what kind of client it is and where it runs.
_DRAWS: Final[Mapping[tuple[str, str | None], tuple[int, int, int]]] = {("app", "macos"): (1, 0, 2), ("cli", None): (1, 1, 0)}
# A plugin that follows a session's events is listed among its clients, and has no screen.
_PLUGIN: Final = ("other", "Lua plugin ")
# Rex gives every block with a screen a method `reset` of its own.
_RENAMED: Final = {MethodName.RESET: "reset_view"}
REX_METHODS: Final[Mapping[str, MethodName]] = {
    _RENAMED.get(method.name, method.name.value): method.name for method in METHODS}
_DESCRIBE: Final = "describe"
_SMALLEST: Final = (20, 5)
_LARGEST: Final = (200, 80)
_BLOCK_ID: Final = re.compile(r"block:[0-9a-f-]{36}")
_CHORD: Final = re.compile(r"alt\+([a-z0-9])")
# Rex's names for the keys that a panel reads. Any other key does nothing here.
_KEYS: Final[Mapping[str, int]] = {
    "up": curses.KEY_UP, "down": curses.KEY_DOWN, "left": curses.KEY_LEFT, "right": curses.KEY_RIGHT, "tab": 9,
    "enter": 10, "backspace": curses.KEY_BACKSPACE, "delete": curses.KEY_DC,
    "pageup": curses.KEY_PPAGE, "pagedown": curses.KEY_NPAGE, "home": curses.KEY_HOME, "end": curses.KEY_END,
}
_ESCAPE: Final = "escape"


class HostCode(StrEnum):
    LINE = "rex_block_line_malformed"
    VERSION = "rex_block_version"
    OPTIONS = "rex_block_options"
    SERVER = "rex_block_server_unknown"
    NOT_ITS_PANEL = "rex_block_not_its_panel"
    KIND = "rex_block_kind"


class HostRefused(ValueError):
    def __init__(self, code: HostCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code


@dataclass(frozen=True, slots=True)
class Open:
    name: str
    state: Path
    workspace: Path
    run: str
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Size:
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Key:
    key: str


@dataclass(frozen=True, slots=True)
class Ask:
    """A method that somebody called through Rex."""

    id: int
    method: str
    args: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class Viewers:
    """Everybody at this Rex server, sent when that changes: what each one runs, and the sessions it looks at."""

    clients: Sequence[object]

    def without_sight(self, session: str) -> set[str]:
        """Who looks at this session and sees no block of ours."""
        return {str(client.get("client_id")) for client in _looking(self.clients, session) if not _draws(client)}


@dataclass(frozen=True, slots=True)
class Close:
    pass


@dataclass(frozen=True, slots=True)
class _Wake:
    """A key's work has ended, so the picture may have changed."""


Order: TypeAlias = Open | Size | Key | Ask | Viewers | Close
Say: TypeAlias = Callable[[Mapping[str, object]], None]
Connect: TypeAlias = "Callable[[Open], AbstractContextManager[Session]]"
Reach: TypeAlias = "Callable[[], tuple[RexLayerClient, str]]"


def decode(line: str) -> tuple[str, Order]:
    """The one decoder of a line from Rex."""
    try:
        raw = json.loads(line)
    except ValueError as error:
        raise HostRefused(HostCode.LINE, "A line is not JSON") from error
    match raw:
        case {"schema": schema} if schema != HOST_SCHEMA:
            raise HostRefused(HostCode.VERSION, f"This build reads {HOST_SCHEMA}")
        case {"schema": _, "block": str(block), "do": str(kind), **rest} if _BLOCK_ID.fullmatch(block):
            return block, _order(kind, rest)
    raise HostRefused(HostCode.LINE, "A line has schema, block and do")


def _order(kind: str, rest: Mapping[str, object]) -> Order:
    match kind, rest:
        case "open", {"name": str(name), "state": str(state), "workspace": str(workspace), "run": str(run),
                      "width": int(width), "height": int(height), **more} if not more:
            if not name or not run or not os.path.isabs(state) or not os.path.isabs(workspace):
                raise HostRefused(HostCode.OPTIONS, "A panel has a name, a run and two full folders")
            return Open(name, Path(state), Path(workspace), run, width, height)
        case "size", {"width": int(width), "height": int(height), **more} if not more:
            return Size(width, height)
        case "key", {"key": str(key), **more} if not more:
            return Key(key)
        case "ask", {"id": int(number), "method": str(method), "args": dict(args), **more} if not more:
            return Ask(number, method, args)
        case "viewers", {"clients": list(clients), **more} if not more and all(isinstance(c, dict) for c in clients):
            return Viewers(clients)
        case "close", more if not more:
            return Close()
    raise HostRefused(HostCode.LINE, "An order is unknown or has the wrong fields")


def options(session: Session, name: str) -> dict[str, str]:
    """What a block needs to find its panel again, also after Rex or this program started anew."""
    client = session.client
    return {"name": name, "state": str(client.state.resolve()), "workspace": str(session.local.workspace), "run": client.run}


def drawn_by_all(clients: object, session: str) -> bool:
    """Whether everybody who looks at this session, by Rex's ``client.list``, can see a block that is not a terminal.

    A server can be newer than the app in front of it. A client that does not say what it is counts as one that cannot,
    and so does nobody at all: a terminal pane is right for whoever comes next.
    """
    seen = _looking(clients, session) if isinstance(clients, list) else []
    return bool(seen) and all(_draws(client) for client in seen)


def _info(client: object) -> object:
    return client.get("info") if isinstance(client, Mapping) else None


def _looking(clients: Sequence[object], session: str) -> list[Mapping[str, object]]:
    def plugin(info: object) -> bool:
        return isinstance(info, Mapping) and info.get("kind") == _PLUGIN[0] and str(info.get("name")).startswith(_PLUGIN[1])

    return [client for client in clients if isinstance(client, Mapping) and session in (client.get("session_ids") or ())
            and not plugin(_info(client))]


def _draws(client: object) -> bool:
    info = _info(client)
    if not isinstance(info, Mapping):
        return False
    kind, version = info.get("kind"), re.match(r"(\d+)\.(\d+)\.(\d+)", str(info.get("version", "")))
    first = _DRAWS.get((str(kind), info.get("platform") if kind == "app" else None))
    return first is not None and version is not None and tuple(map(int, version.groups())) >= first


def contract() -> dict[str, object]:
    """The methods and events that the Lua block declares. It carries a rendered copy, and a test compares the two."""
    def shape(args: Mapping[str, object]) -> dict[str, object]:
        # An empty Lua table is an object to Rex, never a list, so an empty `required` stays out.
        return {name: value for name, value in args.items() if name != "required" or value}

    methods = {_RENAMED.get(m.name, m.name.value): {"description": m.title, "args": shape(m.to_json()["args"])}
               for m in METHODS}
    return {"schema": HOST_SCHEMA, "look_seconds": LIMITS.rex_block_viewers_seconds,
            "program_seconds": LIMITS.rex_block_program_seconds, "methods": methods, "events": [name.value for name in EventName]}


def rendered_blocks(source: str) -> str:
    """``synth_code_blocks.lua`` with the current contract between its markers."""
    head, begin, rest = source.partition("-- synth-code: contract begin\n")
    _, end, tail = rest.partition("-- synth-code: contract end\n")
    assert begin and end, "synth_code_blocks.lua has no contract markers"
    return f"{head}{begin}local contract = rex.json.decode([==[{json.dumps(contract())}]==])\n{end}{tail}"


@contextmanager
def _connect(opened: Open) -> Iterator[Session]:
    from .companion.state import Session
    from .companion.storage import Local

    with Client(opened.state, opened.run) as client:
        yield Session(Local(client, opened.workspace))


def _reach() -> tuple[RexLayerClient, str]:
    """The server that started this program, and never another one."""
    from .rex_scope import rex_client

    server = os.environ.get("REX_SERVER")
    if not server:
        raise HostRefused(HostCode.SERVER, "Rex did not name its server")
    return rex_client(server), server


@dataclass(slots=True)
class _Screen:
    """One Rex block. It has a thread of its own, so a slow session never holds another block."""

    block: str
    opened: Open
    say: Say
    connect: Connect = _connect
    reach: Reach = _reach
    inbox: SimpleQueue[Order | _Wake] = field(default_factory=SimpleQueue)
    size: tuple[int, int] = (0, 0)
    seen: Block | None = None
    viewers: Viewers | None = None
    blind: dict[str, float] = field(default_factory=dict)  # who sees nothing here, and since when
    look_after: float = 0.0

    def run(self) -> None:
        from .companion.rex_pane import Loop, ScriptPane, pane_for
        opened = self.opened
        self.size = (opened.width, opened.height)
        try:
            with self.connect(opened) as session, ThreadPoolExecutor(max_workers=1) as pool:
                if not self._claimed(session):
                    return
                pane = pane_for(session, opened.name)
                if not isinstance(pane, ScriptPane):
                    raise HostRefused(HostCode.KIND, "Only a table or a chart is drawn here")
                pane.worker = self._worker(pool)
                loop = Loop(session, opened.name, pane, self.block, _passing)
                try:
                    while self._turn(session, loop, pane):
                        pass
                finally:
                    loop.leave()
            self.say({"say": "gone", "text": ""})
        except (OSError, ValueError) as error:
            self.say({"say": "gone", "text": refusal_words(str(error)).capitalize()})
        except Exception:
            # A defect. The block must not keep a picture that nothing updates, and the trace goes to Rex's log.
            self.say({"say": "gone", "text": "Unavailable"})
            raise

    def _worker(self, pool: ThreadPoolExecutor) -> UiWorker:
        from .companion.rex_pane import waking

        return UiWorker(lambda fn, *args, **kwargs: waking(pool.submit(fn, *args, **kwargs),
                                                           lambda: self.inbox.put(_Wake())))

    def _claimed(self, session: Session) -> bool:
        """The block can draw before the program that asked for it has recorded it. False when Rex closed it first."""
        from .companion import panels

        until = monotonic() + LIMITS.rex_panel_claim_seconds
        while True:
            receipt = panels._block(session.snapshot()[1], self.opened.name).get("rex") or {}
            if receipt.get("status") == "created":
                if receipt.get("child") == self.block:
                    return True
                raise HostRefused(HostCode.NOT_ITS_PANEL, "This panel is in another pane")
            if monotonic() >= until:
                raise HostRefused(HostCode.NOT_ITS_PANEL, "This panel was not opened here")
            try:
                order = self.inbox.get(timeout=LIMITS.rex_block_look_seconds)
            except Empty:
                continue
            if isinstance(order, Close):
                return False
            if isinstance(order, Size):
                self.size = (order.width, order.height)
            if isinstance(order, Viewers):
                self.viewers = order

    def _gave_way(self, session: Session, loop: Loop) -> bool:
        """Somebody attached who sees nothing here, so the terminal pane took this place."""
        from .companion import panels
        from .rex_layers import RexLayerError
        from .rex_panels import to_terminal

        now = monotonic()
        if self.viewers is not None:
            receipt = panels._block(session.snapshot()[1], self.opened.name).get("rex") or {}
            blind = self.viewers.without_sight(receipt.get("anchor", {}).get("session", ""))
            self.blind, self.viewers = {client: self.blind.get(client, now) for client in blind}, None
        # A command that is over in a moment is nobody who looks.
        if now < self.look_after or not any(now - since >= LIMITS.rex_block_viewers_seconds for since in self.blind.values()):
            return False
        loop.leave()
        loop.previous = None  # the terminal pane may show the same frame, and it is not ours to take away
        try:
            gone = to_terminal(session, self.opened.name, self.block, *self.reach())
        except (OSError, ValueError, RexLayerError) as error:
            # Those who can see the block keep it. The next try waits, so a refusing Rex is not asked without end.
            print(f"{self.opened.name} stays a block: {error}", file=sys.stderr, flush=True)
            self.look_after = monotonic() + LIMITS.rex_view_cli_timeout_seconds
            return False
        self.blind = {}
        return gone

    def _turn(self, session: Session, loop: Loop, pane: object) -> bool:
        if self._gave_way(session, loop):
            return False
        width, height = (min(have, most) for have, most in zip(self.size, _LARGEST, strict=True))
        if width >= _SMALLEST[0] and height >= _SMALLEST[1]:
            if not loop.show(self._paint, width, height):
                return False
            self._tell(pane)
        try:
            order = self.inbox.get(timeout=LIMITS.rex_block_look_seconds)
        except Empty:
            return True
        # Every key that already waits acts before the next picture.
        while True:
            if not self._follow(session, loop, pane, order):
                return False
            if self.inbox.empty():
                return True
            order = self.inbox.get()

    def _follow(self, session: Session, loop: Loop, pane: object, order: Order | _Wake) -> bool:
        match order:
            case Close():
                return False
            case Size(width=width, height=height):
                self.size = (width, height)
            case Key(key=key):
                if (chord := _CHORD.fullmatch(key)) is not None:
                    loop.chord(chord[1])
                elif key in _KEYS:
                    loop.key(None, _KEYS[key])
                elif key == _ESCAPE:
                    loop.back()
                elif len(key) == 1 and key.isprintable():
                    loop.key(None, key)
            case Ask():
                self._answer(session, pane, order)
            case Viewers():
                self.viewers = order
            case _Wake() | Open():
                pass
            case _:
                assert_never(order)
        return True

    def _paint(self, pieces: tuple[Piece, ...], width: int, height: int) -> None:
        self.say({"say": "picture", "lines": [[piece.role, clean_line(piece.text)] for piece in pieces[:height]]})

    def _tell(self, pane: object) -> None:
        """Say what changed in the block on screen, whoever changed it: a key here, the Mac app or a script."""
        shown = pane.shown
        now = None if shown is None else shown.block
        if now is None or now == self.seen:
            return
        if self.seen is None or self.seen.title != now.title or self.seen.id != now.id:
            self.say({"say": "title", "text": clean_line(now.title)})
        if self.seen is not None and self.seen.id == now.id:
            for event in changes(self.seen, now):
                self.say({"say": "event", "event": event_payload(event)})
        self.seen = now

    def _answer(self, session: Session, pane: object, asked: Ask) -> None:
        try:
            wanted = BlockId(pane.document if pane.shown is None else pane.shown.id)
            if asked.method == _DESCRIBE:
                block = read_block(session.client, wanted)
            else:
                name = REX_METHODS.get(asked.method, asked.method)
                block = call_block(session.client, wanted, str(name), asked.args, actor=ActorKind.HUMAN, seen=None).block
            self.say({"say": "answer", "id": asked.id, "document": describe(block)})
        except BlockRefused as refused:
            self.say({"say": "answer", "id": asked.id, "refused": f"{refused.code.value}: {refused}"})
        except (OSError, ValueError) as error:
            self.say({"say": "answer", "id": asked.id, "refused": f"session_unavailable: {error}"})


def _passing(error: Exception) -> bool:
    from .companion.display import _passing as passing

    return passing(error)


def serve(source: IO[str] | None = None, sink: IO[str] | None = None, connect: Connect = _connect,
          reach: Reach = _reach) -> None:
    """Follow Rex's lines until it closes the pipe. Every block then lets go of its panel."""
    source, sink = source or sys.stdin, sink or sys.stdout
    lock, screens, threads = Lock(), {}, []

    def say(block: str | None, body: Mapping[str, object]) -> None:
        with lock:
            sink.write(json.dumps({**body, "block": block}, ensure_ascii=True) + "\n")
            sink.flush()

    try:
        for line in source:
            try:
                block, order = decode(line)
            except HostRefused as refused:
                say(None, {"say": "refused", "text": f"{refused.code.value}: {refused}"})
                continue
            if isinstance(order, Open):
                if (old := screens.pop(block, None)) is not None:
                    old.inbox.put(Close())
                screen = screens[block] = _Screen(block, order, lambda body, block=block: say(block, body), connect, reach)
                thread = Thread(target=screen.run, name=block, daemon=True)
                thread.start()
                threads.append(thread)
            elif (screen := screens.get(block)) is not None:
                screen.inbox.put(order)
                if isinstance(order, Close):
                    del screens[block]
    except BrokenPipeError:
        pass
    finally:
        for screen in screens.values():
            screen.inbox.put(Close())
        for thread in threads:
            thread.join(LIMITS.rex_view_cli_timeout_seconds)
