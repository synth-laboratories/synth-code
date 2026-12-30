"""A runtime for Advisor alone, closed off from this computer and every host but its provider (SUB-314).

Actor: the runtime and adapter that serve Advisor. Operation: file reads, writes and outbound
connections. Resource: the user's files, other sessions and the network. Authority: the profile
below, which macOS enforces for the whole process tree, and on Linux what advisor_bubblewrap.py
shows it. The one open address is a gate in the parent, which tunnels to the provider and nowhere
else and ends with the parent.
"""

from __future__ import annotations

import base64
import hmac
import os
import secrets
import select
import socket
import socketserver
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from . import advisor_bubblewrap, advisor_rules, bubblewrap, private_notes, side_grant, turn_account
from .client import Client
from .credential_files import seatbelt_directory_rules, seatbelt_file_rules
from .enrollment import SHOAL
from .labels import refusal_words
from .limits import LIMITS
from .off_limits import OffLimits
from .script_sandbox import host_import_roots
from .seatbelt import HOMEBREW_LIBRARIES, OWN_SIGNALS, OWN_TERMINALS
from .session import ADVISOR_SANDBOX, connect_runtime

_SEATBELT: Final = Path("/usr/bin/sandbox-exec")
_HEADER_MAX: Final = LIMITS.advisor_gate_header_bytes_max
_TUNNELS_MAX: Final = LIMITS.advisor_gate_tunnels_max
_IDLE_SECONDS: Final = LIMITS.advisor_gate_idle_seconds

_PROFILE: Final = """(version 1)
(deny default)
(allow process-fork process-exec)
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow ipc-posix-shm-read* ipc-posix-shm-write-data ipc-posix-sem)
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.system.notification_center") (global-name "com.apple.system.logger")
  (global-name "com.apple.logd"))
(allow file-read-metadata)
(allow file-read* (literal "/") (subpath "/System") (subpath "/usr") (subpath "/bin") (subpath "/Library/Preferences")
  (subpath "/private/etc") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write* (literal "/dev/null"))
"""

# Who pays, in the closed home of this one state. The runtime inside reads the grant that the launcher put
# there, notes which payer each review began with, and notes once that the grant has ended. Only the
# launcher replaces the grant or takes the end back. The state's own rule allows the writes to the notes.
_PAYER: Final = """(allow file-read* (literal (param "grant")) (literal (param "folder")) (literal (param "ended"))
  (subpath (param "notes")))
(deny file-write* (literal (param "grant")) (literal (param "ended")))
(allow file-write-create (literal (param "ended")))
"""


class SandboxCode(StrEnum):
    PLATFORM = "advisor_sandbox_platform_unsupported"
    STATE_SHARED = "advisor_sandbox_state_shared"
    GRANT_MISSING = "advisor_sandbox_grant_missing"
    WORKSPACE_UNCHECKED = "advisor_sandbox_workspace_unchecked"
    PROGRAMS_HOLD_HOME = "advisor_sandbox_programs_hold_home"


class SandboxRefused(RuntimeError):
    def __init__(self, code: SandboxCode, reason: str) -> None:
        self.code = code.value
        super().__init__(f"{code.value}: {reason}")


@dataclass(frozen=True, slots=True)
class Launch:
    """How the closed runtime starts: the sandbox in front of its command, its folder, its whole environment."""

    prefix: tuple[str, ...]
    environment: dict[str, str]
    directory: Path


class _Tunnel(socketserver.BaseRequestHandler):
    server: Gate

    def handle(self) -> None:
        if not self.server.slots.acquire(blocking=False):
            return self._answer("503 Busy")
        try:
            self._serve()
        except OSError:
            return None
        finally:
            self.server.slots.release()

    def _answer(self, status: str) -> None:
        self.request.sendall(f"HTTP/1.1 {status}\r\nConnection: close\r\n\r\n".encode())

    def _serve(self) -> None:
        self.request.settimeout(LIMITS.advisor_gate_connect_seconds)
        head = b""
        while b"\r\n\r\n" not in head:
            block = self.request.recv(1024)
            if not block or len(head) + len(block) > _HEADER_MAX:
                return self._answer("400 Bad Request")
            head += block
        first, *lines = head.split(b"\r\n\r\n", 1)[0].split(b"\r\n")
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(b":") for line in lines)}
        if not hmac.compare_digest(headers.get(b"proxy-authorization", b""), self.server.credential):
            return self._answer("407 Proxy Authentication Required")
        host, port = self.server.provider
        if first.split(b" ")[:2] != [b"CONNECT", f"{host}:{port}".encode()]:
            return self._answer("403 Forbidden")
        if self.server.shut.is_set():
            return self._answer("503 Rules Unavailable")
        with self.server.dial() as upstream:
            self._answer_open()
            self._splice(upstream)

    def _answer_open(self) -> None:
        self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

    def _splice(self, upstream: socket.socket) -> None:
        peers = {self.request: upstream, upstream: self.request}
        while ready := select.select(list(peers), [], [], _IDLE_SECONDS)[0]:
            for source in ready:
                block = source.recv(65_536)
                if not block:
                    return
                peers[source].sendall(block)


class Gate(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, provider: tuple[str, int]) -> None:
        self.provider = provider
        self.secret = secrets.token_urlsafe(32)
        self.credential = b"Basic " + base64.b64encode(f"advisor:{self.secret}".encode())
        self.slots = threading.BoundedSemaphore(_TUNNELS_MAX)
        self.door: _Door | None = None
        self.shut = threading.Event()
        super().__init__(("127.0.0.1", 0), _Tunnel)

    def dial(self) -> socket.socket:
        return socket.create_connection(self.provider, timeout=LIMITS.advisor_gate_connect_seconds)

    def close_for_good(self) -> None:
        """Let nothing more out: the person's rules no longer reach the sandbox."""
        self.shut.set()

    def answer_at(self, path: Path) -> None:
        """Answer at a socket too, for a sandbox that does not have this computer's loopback."""
        path.unlink(missing_ok=True)  # Left by a parent that was killed.
        self.door = _Door(self, path)
        threading.Thread(target=self.door.serve_forever, name="advisor-door", daemon=True).start()

    def server_close(self) -> None:
        if self.door is not None:
            self.door.shutdown()
            self.door.server_close()
        super().server_close()

    @property
    def url(self) -> str:
        return f"http://advisor:{self.secret}@127.0.0.1:{self.server_address[1]}"


class _Door(socketserver.ThreadingUnixStreamServer):
    """The socket of a gate. The gate serves what connects here as if it had connected to the gate."""

    daemon_threads = True

    def __init__(self, gate: Gate, path: Path) -> None:
        self.gate = gate
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            # The path of a socket has a small limit, and a state may lie deeper.
            super().__init__(f"/proc/self/fd/{folder}/{path.name}", _Tunnel)
        finally:
            os.close(folder)

    def finish_request(self, request: socket.socket, client_address: tuple[str, int]) -> None:
        self.gate.finish_request(request, client_address)


@contextmanager
def provider_gate(host: str, port: int = 443) -> Iterator[Gate]:
    with Gate((host, port)) as gate:
        thread = threading.Thread(target=gate.serve_forever, name="advisor-gate", daemon=True)
        thread.start()
        try:
            yield gate
        finally:
            gate.shutdown()
            thread.join(timeout=LIMITS.advisor_gate_stop_seconds)


def _seatbelt(state: Path, workspace: Path, grant: Path, gate: Gate, programs: Sequence[Path]) -> tuple[str, ...]:
    readable = dict.fromkeys(str(path.resolve()) for path in (*programs, workspace))
    params: dict[str, object] = {"state": str(state)} | {f"read{i}": path for i, path in enumerate(readable)}
    reads = " ".join(f'(subpath (param "read{i}"))' for i in range(len(readable)))
    profile = (
        _PROFILE + OWN_SIGNALS + OWN_TERMINALS
        + f"(allow file-read* {reads})\n" + HOMEBREW_LIBRARIES
        + '(allow file-read* file-write* file-ioctl (subpath (param "state")))\n'
        + '(allow network-bind network-inbound network-outbound (subpath (param "state")))\n'
        + "(allow system-socket)\n"
        + f'(allow network-outbound (remote ip "localhost:{gate.server_address[1]}"))\n'
        + seatbelt_directory_rules() + seatbelt_file_rules()
        + _PAYER + private_notes.seatbelt_rules()
    )
    rules = advisor_rules.folders(state / ADVISOR_SANDBOX / "home")
    # The folders between the state and the grant or the rules: renamed, they would take the rules below with them.
    above = [*(place for place in grant.parents if place.is_relative_to(state) and place != state), *rules]
    profile += "(deny file-write-unlink " + " ".join(f'(literal (param "above{i}"))' for i in range(len(above))) + ")\n"
    lists = [str(folder / name) for folder in rules for name in advisor_rules.LISTS]
    profile += "(deny file-write* " + " ".join(f'(literal (param "rules{i}"))' for i in range(len(lists))) + ")\n"
    params |= {"grant": str(grant), "folder": str(grant.parent), "ended": str(grant.with_name(side_grant.ENDED_FILENAME)),
               "notes": str(grant.with_name(turn_account.DIRECTORY))} | {f"above{i}": str(path) for i, path in enumerate(above)}
    params |= {f"rules{i}": path for i, path in enumerate(lists)}
    closed: dict[str, Path] = {}
    profile += OffLimits.here(workspace).seatbelt_rules(closed)
    defines = [item for name, value in (params | closed).items() for item in ("-D", f"{name}={value}")]
    return (str(_SEATBELT), *defines, "-p", profile)


def _bubblewrap(bwrap: Path, state: Path, workspace: Path, gate: Gate, programs: Sequence[Path], *,
                named: Path) -> tuple[str, ...]:
    wide = next((path for path in programs if Path.home().resolve().is_relative_to(path.resolve())), None)
    if wide is not None:
        # Every program folder is shown whole, with the sockets and sessions in it.
        raise SandboxRefused(SandboxCode.PROGRAMS_HOLD_HOME, f"{wide} holds your home folder; use a Python in a folder of its own")
    door = state / ADVISOR_SANDBOX / "gate.sock"
    try:
        prefix = advisor_bubblewrap.command(bwrap, state, workspace, programs, door, gate.server_address[1], named=named)
    except bubblewrap.CredentialScanLimit as limit:
        reason = "the workspace has too many files to look through for credentials"
        raise SandboxRefused(SandboxCode.WORKSPACE_UNCHECKED, reason) from limit
    gate.answer_at(door)
    return prefix


def _admit(bwrap: Path) -> None:
    """Refuse before anything is written or listens: without a sandbox nothing runs."""
    if sys.platform == "darwin" and _SEATBELT.is_file():
        return
    if sys.platform != "linux":
        raise SandboxRefused(SandboxCode.PLATFORM, "this system has no Advisor sandbox")
    try:
        bubblewrap.require(bwrap)
    except bubblewrap.SandboxRefused as refused:
        reason = f"Advisor was not started. {refusal_words(refused.code.value)} ({refused.code})"
        raise SandboxRefused(SandboxCode.PLATFORM, reason) from refused


def prepare(state: Path, workspace: Path, source: Path, origin: str, gate: Gate, code: Sequence[Path] = (),
            *, bwrap: Path = bubblewrap.BWRAP) -> Launch:
    """A home inside the runtime's own state with the grant in it, and the launch that sees only those."""
    _admit(bwrap)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    named, state = state, state.resolve(strict=True)
    marker = state / ADVISOR_SANDBOX
    if (state / "journal.sqlite").exists() and not marker.is_dir():
        raise SandboxRefused(SandboxCode.STATE_SHARED, "Advisor's runtime needs a --state of its own")
    home = marker / "home"
    grant = home / ".config" / "synth" / side_grant.FILENAME
    if any(map(advisor_bubblewrap.links, (home / "tmp", grant))):
        # What ran inside may write its state, and must not lead this process out of it.
        raise SandboxRefused(SandboxCode.STATE_SHARED, "the --state holds a link where the sandbox keeps its own files")
    (home / "tmp").mkdir(mode=0o700, parents=True, exist_ok=True)
    side_grant.install(source, origin, grant)
    workspace = workspace.resolve(strict=True)
    advisor_rules.copy(home, workspace)
    programs = (Path(sys.prefix), Path(sys.base_prefix), *host_import_roots(), *code)
    mac = sys.platform == "darwin"
    prefix = (_seatbelt(state, workspace, grant, gate, programs) if mac
              else _bubblewrap(bwrap, state, workspace, gate, programs, named=named))
    environment = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TMPDIR": str(home / "tmp"),
                   "LANG": "en_US.UTF-8" if mac else "C.UTF-8", "HTTPS_PROXY": gate.url} | advisor_rules.environment(home)
    return Launch(prefix, environment, workspace)


@contextmanager
def side_inference(client: Client, workspace: Path, source: Path | None, *, confined: bool,
                   bwrap: Path = bubblewrap.BWRAP) -> Iterator[None]:
    """What pays for side agents while one external host is served, and where they run."""
    if confined and source is None:
        # The sandbox hides the sign-in, so a runtime without a grant could not run a single review.
        raise SandboxRefused(SandboxCode.GRANT_MISSING, "add --inference-grant")
    if confined:
        _admit(bwrap)
        with provider_gate(SHOAL.removeprefix("https://")) as gate:
            launch = prepare(client.state, workspace, source, SHOAL, gate, bwrap=bwrap)
            connect_runtime(client, workspace, launch)
            with advisor_rules.kept_current(Path(launch.environment["HOME"]), launch.directory, gate.close_for_good):
                yield
        return
    if source is not None:
        side_grant.install(source, SHOAL)
    yield
