"""How a sandboxed command reaches its proxy, and nothing else (SUB-1525).

On a Mac the launcher opens a port of this computer's loopback, and Seatbelt lets the command connect to that
port alone. On Linux the command has a network of its own with nothing in it. A starter inside the sandbox
listens there, hands the listening socket out through a descriptor, and becomes the command only after the proxy
answered. So on both systems the launcher's descriptors reach the supervisor, and the proxy runs there. When it
does not start, the command does not run.
"""

from __future__ import annotations

import contextlib
import socket
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from .egress_address import open_public
from .egress_proxy import Dial, EgressProxy, serving
from .egress_record import RECORD, EgressRecord
from .egress_sites import HTTPS, Site, Sites, sites_of
from .key_broker import KEY_RECORD, KeyBroker, KeyRecord
from .key_rule import KeyRule
from .key_services import Grant, grants_of
from .key_store import KeyStore, StoreFailed, keychain

__all__ = ("Door", "WayOut", "door", "way_out")

Broker = Callable[[tuple[Grant, ...], KeyStore, KeyRecord, KeyRule], KeyBroker]
_LOOPBACK: Final = "127.0.0.1"
# In a network of the command's own nothing else can hold it.
_INSIDE_PORT: Final = 3128
_READY: Final = b"1"
_NOT_OPEN: Final = "Synth Code: the way out did not open, so the command did not run"
_START: Final = f"""import os, socket, sys
way, port = socket.socket(fileno=int(sys.argv[1])), int(sys.argv[2])
try:
    with socket.create_server(("{_LOOPBACK}", port)) as listener:
        socket.send_fds(way, [b"1"], [listener.fileno()])
    ready = way.recv(1) == {_READY!r}
except OSError:
    ready = False
if not ready:
    sys.exit("{_NOT_OPEN}")
way.close()
os.execvp(sys.argv[3], sys.argv[3:])
"""


@dataclass(frozen=True, slots=True)
class Door:
    """PORT is where the command finds the proxy. OUTER stays with the supervisor: the listening socket on a Mac,
    the end that receives one on Linux. INNER is the starter's end there."""

    port: int
    outer: int
    inner: int | None = None

    @property
    def descriptors(self) -> tuple[int, ...]:
        return (self.outer,) if self.inner is None else (self.outer, self.inner)

    def started(self, program: Sequence[str]) -> list[str]:
        """PROGRAM as it runs inside the sandbox."""
        if self.inner is None:
            return list(program)
        return [sys.executable, "-I", "-S", "-c", _START, str(self.inner), str(self.port), *program]

    def job(self, project: Path, lists: Sequence[Path] | None, keys: Sequence[str] = (),
            rule: KeyRule | None = None, only: Sequence[str] | None = None) -> dict[str, object]:
        """What the supervisor needs. It holds no secret: other commands may read a job. Without LISTS no site is
        open, and the way out leads to the uses of KEYS only, under RULE. ONLY leaves these hosts of the listed sites open."""
        return {"port": self.port, "outer": self.outer, "inner": self.inner, "project": str(project),
                "lists": None if lists is None else [str(folder) for folder in lists], "keys": list(keys),
                "rule": None if rule is None else rule.job(), "only": None if only is None else list(only)}


@contextmanager
def door() -> Iterator[Door]:
    """Open until the supervisor has its own copies of the descriptors."""
    if sys.platform == "darwin":
        with socket.create_server((_LOOPBACK, 0)) as listener:
            yield Door(listener.getsockname()[1], listener.fileno())
        return
    outer, inner = socket.socketpair()
    with outer, inner:
        yield Door(_INSIDE_PORT, outer.fileno(), inner.fileno())


@dataclass(frozen=True, slots=True)
class WayOut:
    """What the supervisor adds to one command: variables, descriptors, and at the end what was refused."""

    environment: Mapping[str, str]
    descriptors: tuple[int, ...] = ()
    record: EgressRecord | None = None
    keys: KeyRecord | None = None

    def refusals(self) -> tuple[str, ...]:
        sites = () if self.record is None else tuple(refusal.words for refusal in self.record.refusals())
        return (*sites, *(() if self.keys is None else self.keys.refusals()))


@contextmanager
def way_out(job: Mapping[str, object] | None, root: Path, *, dial: Dial = open_public,
            broker: Broker = KeyBroker, store: Callable[[], KeyStore] = keychain) -> Iterator[WayOut]:
    """The proxy of one command, by what :meth:`Door.job` wrote. Raises OSError when it cannot start."""
    if job is None:
        yield WayOut({})
        return
    project, lists = Path(str(job["project"])), job["lists"]
    record, keys = EgressRecord(root / RECORD), None
    grants = grants_of(job["keys"])
    if grants:
        if job["rule"] is None:
            raise OSError("a key needs the project's rule")
        keys = KeyRecord(root / KEY_RECORD)
        try:
            kept = store()
        except StoreFailed as error:
            raise OSError(str(error)) from error
    only = job.get("only")

    def sites() -> Sites:
        if lists is None:
            return Sites(frozenset())
        listed = sites_of(project, map(Path, lists))
        return listed if only is None else Sites(frozenset(site for host in only if listed.allows(host, HTTPS) for site in (Site(host),)))

    proxy = EgressProxy(sites,
                        record, dial=dial, broker=broker(grants, kept, keys, KeyRule.of_job(job["rule"])) if grants else None)
    inner = job["inner"]
    descriptors = () if inner is None else (int(inner),)
    out = WayOut(proxy.environment(int(job["port"])), descriptors, record, keys)
    outer = socket.socket(fileno=int(job["outer"]))
    if inner is None:
        with serving(proxy, outer):
            yield out
        return
    with outer:
        threading.Thread(target=_serve_inside, args=(proxy, outer), name="egress-door", daemon=True).start()
        yield out


def _serve_inside(proxy: EgressProxy, outer: socket.socket) -> None:
    """Serve each listening socket that a starter hands out. A second one comes when the sandbox starts again."""
    with contextlib.suppress(OSError):  # The command is over, and the door is closed.
        while True:
            message, descriptors, _, _ = socket.recv_fds(outer, 1, 1)
            if not message or not descriptors:
                return
            listener = socket.socket(fileno=descriptors[0])
            threading.Thread(target=_serve_one, args=(proxy, listener, outer), name="egress-inside", daemon=True).start()


def _serve_one(proxy: EgressProxy, listener: socket.socket, outer: socket.socket) -> None:
    with serving(proxy, listener):
        outer.sendall(_READY)
        threading.Event().wait()
