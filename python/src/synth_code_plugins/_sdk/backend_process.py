"""OS-confined execution of a locked first-party backend. No host credentials on the wire."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from synth_code import bubblewrap, bubblewrap_filter
from synth_code.limits import LIMITS
from synth_code.process_group import signal_group
from synth_code.seatbelt import HOMEBREW_LIBRARIES

from .contracts import Permission

__all__ = ["PHASES", "BackendRefused", "BuildLaneAccess", "DockerAccess", "invoke_backend", "lane_home"]

_MAX_BYTES = LIMITS.backend_process_bytes_max
# One approved launch's scoped Shoal grant (Hillclimb >= 0.2.1 reads it from this name).
SCOPED_GRANT_ENV = "SHOAL_API_KEY"
_SCOPED_GRANT_CHARS_MAX = 4096
# Symlink hops followed from a venv's `python` to its interpreter (uv: venv -> minor link -> real); lane:linuxq.
_INTERPRETER_LINK_HOPS_MAX = 8
# SYN-6385: runtime-backed verbs run twice. ``plan`` replies with one typed
# operation (raw frame, parsed by the host against runtime_ops); ``project``
# receives the host's operation_result and replies with the declared result.
PHASES = ("plan", "project")


# A worker's own refusal sentence, carried as ``detail``: bounded and printable only.
_DETAIL_CHARS = 240
_NEXT_ACTION_CHARS = 400
_UNPRINTABLE = re.compile(r"[^\x20-\x7e]")


class BackendRefused(ValueError):
    """Typed plugin refusal. ``detail`` is the worker's bounded reason, or None when it gave none."""

    def __init__(
        self, code: str, stage: str, cause: str, detail: str | None = None,
        next_action: str | None = None,
    ):
        super().__init__(f"{stage}: {code} ({cause})")
        self.code, self.stage, self.cause, self.detail = code, stage, cause, detail
        self.next_action = next_action

    def payload(self):
        payload = {
            "service": "plugins",
            "code": self.code,
            "stage": self.stage,
            "cause": self.cause,
        }
        if self.detail is not None:
            payload["detail"] = self.detail
        if self.next_action is not None:
            payload["next_action"] = self.next_action
        return payload


@dataclass(frozen=True, slots=True)
class DockerAccess:
    """The host's resolved Docker CLI and daemon socket for one approved launch spawn.

    ``cli`` is the path every run execs, whose basename stays ``docker`` (a multi-call
    binary such as OrbStack's ``docker-tools`` dispatches on argv0); its directory is real.
    ``executable`` is the real file it links to (``cli`` itself when it is not a link), and
    ``socket`` is a real path. Only ``invoke_backend(docker=...)`` for a pack
    that declares ``Permission.DOCKER`` can carry one; every other spawn gets neither.
    """

    cli: Path
    executable: Path
    socket: Path


@dataclass(frozen=True, slots=True)
class BuildLaneAccess:
    """A host build lane for one approved launch spawn: its client binary and service socket.

    ``cli`` and ``socket`` are real paths (symlinks resolved); ``cli_link`` and ``socket_link``
    are where, relative to ``HOME``, the pack's tools look for them. The spawn's ``HOME``
    becomes the persistent, host-owned ``<state>.lane-home`` holding those two links: a
    detached daemon resolves them long after the per-dispatch private directory is gone, and
    the pack can read it but never write it (it is outside the writable state directory). Only a pack
    that declares ``Permission.BUILD_LANE`` can carry one; every other spawn gets neither.
    """

    cli: Path
    socket: Path
    cli_link: PurePosixPath
    socket_link: PurePosixPath


LANE_HOME_SUFFIX = ".lane-home"


def lane_home(state: Path) -> Path:
    """The host-owned HOME of a build-lane spawn: a sibling of, never inside, its state."""
    return state.with_name(state.name + LANE_HOME_SUFFIX)


def _plant_lane_home(state: Path, lane: BuildLaneAccess) -> Path:
    home = lane_home(state)
    for link, target in ((lane.cli_link, lane.cli), (lane.socket_link, lane.socket)):
        if link.is_absolute() or ".." in link.parts:
            raise BackendRefused("plugin_request_invalid", "encode", "build_lane_link")
        path = home / link
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if any(part.is_symlink() for part in (home, *path.parents) if part.is_relative_to(home)):
            raise BackendRefused("plugin_request_invalid", "encode", "build_lane_home_redirected")
        path.unlink(missing_ok=True)
        path.symlink_to(target)
    return home


# macOS name resolution goes through this socket; an IP-network pack needs it, nothing else.
_RESOLVER_SOCKET = "/private/var/run/mDNSResponder"


def _worker_detail(reported: dict) -> str | None:
    """The worker's ``cause`` as a single bounded printable line; None when absent or blank."""
    cause = reported.get("cause")
    if not isinstance(cause, str) or not cause.strip():
        return None
    return _UNPRINTABLE.sub("?", cause.strip())[:_DETAIL_CHARS]


def _linked_prefixes(python: Path) -> list[Path]:
    """Interpreter prefixes the venv's `python` symlink chain passes through under another name.

    uv points a venv at its minor-version link (`cpython-3.13-...` -> `cpython-3.13.18-...`); bwrap
    binds the real prefix only, so each hop's `<prefix>` must also be bound at its linked name or
    the exec fails with ENOENT (lane:linuxq, C2 public wheel: glyph `describe` worker_exit).
    """
    prefixes: list[Path] = []
    hop = python.absolute()
    for _ in range(_INTERPRETER_LINK_HOPS_MAX):
        if not hop.is_symlink():
            break
        hop = (hop.parent / os.readlink(hop)).absolute()
        prefix = hop.parent.parent
        if prefix != prefix.resolve() and prefix not in prefixes:
            prefixes.append(prefix)
    return prefixes


def _worker_next_action(reported: dict) -> str | None:
    """The worker's fix-it ``next_action`` as one bounded printable line; None when absent."""
    action = reported.get("next_action")
    if not isinstance(action, str) or not action.strip():
        return None
    return _UNPRINTABLE.sub("?", action.strip())[:_NEXT_ACTION_CHARS]


def _sbpl_quote(path: str | Path) -> str:
    """Quote a path for a macOS Seatbelt profile without ASCII-escaping non-ASCII UTF-8."""
    return json.dumps(str(path), ensure_ascii=False)


def _command(
    python,
    base,
    module,
    state,
    private,
    permissions,
    read_paths=(),
    writable_state=True,
    docker: DockerAccess | None = None,
    build_lane: BuildLaneAccess | None = None,
):
    bootstrap = Path(__file__).with_name("backend_bootstrap.py").resolve()
    network = Permission.NETWORK in permissions
    spawn = Permission.SUBPROCESS in permissions
    if sys.platform == "darwin":
        # Seatbelt subpath rules match canonical kernel paths (e.g. /private/tmp, not /tmp).
        # Resolve python's env root without dereferencing the venv's bin/python symlink itself.
        base_real = Path(base).resolve()
        env_root = Path(python).parent.parent.resolve()
        private_real = Path(private).resolve()
        state_real = Path(state).resolve()
        # Only these interpreter, dependency and system library trees are visible.
        reads = [
            base_real,
            env_root,
            private_real,
            state_real,
            "/System",
            "/usr/lib",
            "/usr/share",
            "/Library/Apple",
            "/dev/null",
            "/dev/urandom",
            "/dev/random",
            bootstrap,
            *(Path(path).resolve() for path in read_paths),
        ]
        rules = [
            "(version 1)",
            "(deny default)",
            "(allow sysctl-read)",
            '(allow mach-lookup (global-name "com.apple.system.logger"))',
            '(allow file-read* (literal "/"))',
            "(allow file-read-metadata)",
            '(allow file-write-data (literal "/dev/null"))',
            "(allow signal (target self))",
            HOMEBREW_LIBRARIES,
        ]
        for path in reads:
            rules.append(f"(allow file-read* (subpath {_sbpl_quote(path)}))")
        for path in (private_real, state_real) if writable_state else (private_real,):
            rules.append(f"(allow file-write* (subpath {_sbpl_quote(path)}))")
        rules.append(
            f"(allow process-exec (literal {_sbpl_quote(python.resolve())}))"
        )
        # Homebrew's and python.org's Python is a framework: its `python` starts this program of the same install.
        framework = python.resolve().parent.parent / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
        if framework.is_file():
            rules.append(f"(allow process-exec (literal {_sbpl_quote(framework.resolve())}))")
        # Every pack may serve and reach Unix sockets in its own state directory only
        # (a detached daemon's control socket); never any other path.
        own = _sbpl_quote(state_real)
        rules.append(f"(allow network-bind (local unix-socket (subpath {own})))")
        rules.append(f"(allow network-outbound (remote unix-socket (subpath {own})))")
        if spawn:
            rules.extend(
                [
                    "(allow process-fork)",
                    '(allow file-read* (subpath "/bin") (subpath "/usr/bin"))',
                    f"(allow process-exec (subpath {_sbpl_quote(env_root)}))",
                    '(allow process-exec (subpath "/usr/bin") (subpath "/bin"))',
                ]
            )
        if network:
            # IP traffic and the system resolver; no ambient Unix socket (e.g. Docker's).
            rules.append("(allow network-outbound (remote ip))")
            rules.append(
                f"(allow network-outbound (remote unix-socket (path-literal {_sbpl_quote(_RESOLVER_SOCKET)})))"
            )
        if docker is not None:
            cli, sock = _sbpl_quote(docker.cli), _sbpl_quote(docker.socket)
            real = _sbpl_quote(docker.executable)
            rules.extend(
                [
                    # Only the approved launch spawn (the one granted Docker) starts Hillclimb's
                    # daemon, which serves each role effect through a local TCP proxy (live16-gepa8:
                    # "loopback proxy listener failed" left the proposer in doubt). Seatbelt's
                    # `local ip` cannot narrow below localhost-or-any, so the spawn scopes it.
                    '(allow network-bind network-inbound (local ip "localhost:*"))',
                    f"(allow file-read* (literal {cli}) (literal {real}))",
                    f"(allow process-exec (literal {cli}) (literal {real}))",
                    f"(allow file-read* (literal {sock}))",
                    f"(allow network-outbound (remote unix-socket (path-literal {sock})))",
                ]
            )
        if build_lane is not None:
            cli, sock = _sbpl_quote(build_lane.cli), _sbpl_quote(build_lane.socket)
            rules.extend(
                [
                    f"(allow file-read* (subpath {_sbpl_quote(lane_home(state_real))}))",
                    f"(allow file-read* (literal {cli}))",
                    f"(allow process-exec (literal {cli}))",
                    f"(allow file-read* (literal {sock}))",
                    f"(allow network-outbound (remote unix-socket (path-literal {sock})))",
                ]
            )
        return [
            "/usr/bin/sandbox-exec",
            "-p",
            "\n".join(rules),
            str(python),
            "-I",
            "-S",
            "-B",
            "-X",
            f"pycache_prefix={private_real}",
            str(bootstrap),
            module,
            str(env_root),
            str(int(spawn)),
            str(int(network)),
        ]
    if sys.platform != "linux":
        raise BackendRefused("plugin_sandbox_unavailable", "launch", "unsupported_host")
    try:
        bwrap = bubblewrap.require()
    except bubblewrap.SandboxRefused as error:
        raise BackendRefused("plugin_sandbox_unavailable", "launch", str(error)) from error
    command = [
        bwrap,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    if network:
        command += ["--share-net"]
        for etc_path in (
            "/etc/resolv.conf",
            "/etc/hosts",
            "/etc/nsswitch.conf",
            "/etc/ssl",
            "/etc/pki/tls",
            "/etc/pki/ca-trust",
            "/etc/ca-certificates",
        ):
            command += ["--ro-bind-try", etc_path, etc_path]
    for path in (
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        base,
        python.parent.parent,
        *read_paths,
    ):
        if Path(path).exists():
            command += ["--ro-bind", str(path), str(path)]
    for target in _linked_prefixes(python):  # lane:linuxq
        command += ["--ro-bind", str(target.resolve()), str(target)]
    if docker is not None:
        command += ["--ro-bind", str(docker.cli), str(docker.cli)]
        command += ["--bind", str(docker.socket), str(docker.socket)]
    if build_lane is not None:
        command += ["--ro-bind", str(build_lane.cli), str(build_lane.cli)]
        command += ["--ro-bind", str(lane_home(state)), str(lane_home(state))]
        command += ["--bind", str(build_lane.socket), str(build_lane.socket)]
    command += ["--bind", str(private), str(private)]
    command += ["--bind" if writable_state else "--ro-bind", str(state), str(state)]
    # Load seccomp before any pack or site initialization.
    command += [
        "--ro-bind",
        str(bootstrap),
        "/bootstrap.py",
        "--remount-ro",
        "/tmp",
        "--remount-ro",
        "/",
        "--chdir",
        str(private),
        "--",
        str(python),
        "-I",
        "-S",
        "-B",
        "-X",
        f"pycache_prefix={private}",
        "/bootstrap.py",
        module,
        str(python.parent.parent),
        str(int(spawn)),
        str(int(network)),
    ]
    # Without the network the bootstrap refuses every socket. With `--share-net` the host
    # network namespace is shared (including Linux abstract AF_UNIX sockets), so apply the
    # AF_UNIX seccomp filter whenever network is granted unless an explicit host Unix socket
    # (Docker or build lane) was approved for this spawn.
    return bubblewrap_filter.closed(command) if network and docker is None and build_lane is None else command


def invoke_backend(
    python: Path,
    base: Path,
    module: str,
    state: Path,
    permissions,
    request,
    *,
    timeout: float = 10,
    read_paths=(),
    writable_state=True,
    phase: str | None = None,
    operation_result: dict | None = None,
    scoped_grant: str | None = None,
    docker: DockerAccess | None = None,
    build_lane: BuildLaneAccess | None = None,
):
    """Run one sandboxed dispatch.

    ``docker`` is the host's Docker CLI and socket for one owner-approved launch of a
    pack that declares ``Permission.DOCKER`` (and ``subprocess``); the spawn gets
    ``DOCKER_HOST`` naming that socket and the CLI's directory on ``PATH``.

    ``scoped_grant`` is one owner-approved launch's minted Shoal session token. It is
    added as ``SHOAL_API_KEY`` to this spawn's environment only; no other dispatch
    and no ambient variable ever carries it.

    With ``phase=None`` the request is sent unchanged and the reply's ``result``
    object is returned (pre-SYN-6385 behavior). With ``phase="plan"`` the raw reply
    frame is returned as bytes for ``runtime_ops.parse_plan_reply``; worker error
    envelopes are still refused here. With ``phase="project"`` the request carries
    ``context.operation_result`` and the ``result`` object is returned.
    """
    if phase is not None:
        if phase not in PHASES:
            raise BackendRefused("plugin_request_invalid", "encode", "phase")
        if (phase == "project") != (operation_result is not None):
            raise BackendRefused(
                "plugin_request_invalid", "encode", "operation_result_phase"
            )
        context = {**request.get("context", {}), "phase": phase}
        if operation_result is not None:
            context["operation_result"] = operation_result
        request = {**request, "context": context}
    elif operation_result is not None:
        raise BackendRefused("plugin_request_invalid", "encode", "operation_result_phase")
    if not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*", module, re.ASCII):
        raise BackendRefused("plugin_backend_invalid", "launch", "module_name")
    if docker is not None and not {Permission.DOCKER, Permission.SUBPROCESS} <= set(permissions):
        raise BackendRefused("plugin_request_invalid", "encode", "docker_undeclared")
    if build_lane is not None and not {Permission.BUILD_LANE, Permission.SUBPROCESS} <= set(permissions):
        raise BackendRefused("plugin_request_invalid", "encode", "build_lane_undeclared")
    encoded = json.dumps(request, allow_nan=False).encode()
    if len(encoded) > _MAX_BYTES:
        raise BackendRefused("plugin_request_invalid", "encode", "request_size")
    state = state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pack-") as directory:
        private = Path(directory).resolve()
        locale = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
        environment = {
            "HOME": str(private),
            "TMPDIR": str(private),
            "XDG_CACHE_HOME": str(private),
            "PATH": "/usr/bin:/bin",
            "LANG": locale,
            "LC_ALL": locale,
            # A spawned interpreter (no `-I`) neither writes nor reads bytecode caches in
            # the sealed environment; the worker itself gets the same via `-B -X`.
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(private),
        }
        if scoped_grant is not None:
            if (
                not isinstance(scoped_grant, str)
                or not 0 < len(scoped_grant) <= _SCOPED_GRANT_CHARS_MAX
                or not scoped_grant.isprintable()
                or not scoped_grant.isascii()
            ):
                raise BackendRefused("plugin_request_invalid", "encode", "scoped_grant")
            environment[SCOPED_GRANT_ENV] = scoped_grant
        if docker is not None:
            environment["DOCKER_HOST"] = f"unix://{docker.socket}"
            environment["PATH"] = f"{docker.cli.parent}:{environment['PATH']}"
        if build_lane is not None and writable_state:
            environment["HOME"] = str(_plant_lane_home(state, build_lane))
        elif build_lane is not None:
            raise BackendRefused("plugin_request_invalid", "encode", "build_lane_read_only")
        command = _command(
            python.absolute(),
            base.resolve(),
            module,
            state,
            private,
            permissions,
            read_paths,
            writable_state,
            docker,
            build_lane,
        )
        with tempfile.TemporaryFile(dir=private) as input_file:
            input_file.write(encoded)
            input_file.seek(0)
            return _exchange(
                command, environment, private, input_file, timeout, raw=phase == "plan"
            )


def _exchange(command, environment, private, input_file, timeout, *, raw=False):
    try:
        child = subprocess.Popen(
            command,
            stdin=input_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            cwd=private,
            env=environment,
            start_new_session=True,
        )
    except OSError as error:
        raise BackendRefused(
            "plugin_sandbox_unavailable", "launch", type(error).__name__
        ) from error
    deadline = time.monotonic() + timeout
    data = bytearray()
    try:
        with selectors.DefaultSelector() as poll:
            poll.register(child.stdout, selectors.EVENT_READ)
            while True:
                if (
                    not poll.select(max(0, deadline - time.monotonic()))
                    or time.monotonic() > deadline
                ):
                    raise BackendRefused("plugin_backend_timeout", "read", "deadline")
                chunk = os.read(child.stdout.fileno(), 8192)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > _MAX_BYTES:
                    raise BackendRefused(
                        "plugin_output_invalid", "read", "response_size"
                    )
        if child.wait(timeout=max(0, deadline - time.monotonic())) != 0:
            raise BackendRefused("plugin_backend_failed", "exit", "worker_exit")
    except subprocess.TimeoutExpired as error:
        raise BackendRefused("plugin_backend_timeout", "exit", "deadline") from error
    finally:
        signal_group(child.pid, signal.SIGKILL)
        child.wait()
        child.stdout.close()
    try:
        reply = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise BackendRefused(
            "plugin_output_invalid", "decode", "invalid_json"
        ) from error
    if (
        not isinstance(reply, dict)
        or type(reply.get("version")) is not int
        or reply["version"] != 1
    ):
        raise BackendRefused("plugin_output_invalid", "decode", "version")
    if set(reply) == {"version", "error"} and isinstance(reply["error"], dict):
        # A backend controls its output. Never copy arbitrary diagnostics into the operator terminal.
        code = reply["error"].get("code")
        safe = isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
        raise BackendRefused(
            "plugin_backend_refused",
            "backend",
            code if safe else "worker_refusal",
            _worker_detail(reply["error"]),
            _worker_next_action(reply["error"]),
        )
    if raw:
        return bytes(data)
    if set(reply) != {"version", "result"} or not isinstance(reply["result"], dict):
        raise BackendRefused("plugin_output_invalid", "decode", "envelope")
    return reply["result"]
