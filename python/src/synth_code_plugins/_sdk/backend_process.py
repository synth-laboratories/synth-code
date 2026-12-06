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
from pathlib import Path

from .contracts import Permission

__all__ = ["PHASES", "BackendRefused", "invoke_backend"]

_MAX_BYTES = 64 * 1024
# SYN-6385: runtime-backed verbs run twice. ``plan`` replies with one typed
# operation (raw frame, parsed by the host against runtime_ops); ``project``
# receives the host's operation_result and replies with the declared result.
PHASES = ("plan", "project")


class BackendRefused(ValueError):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(f"{stage}: {code} ({cause})")
        self.code, self.stage, self.cause = code, stage, cause

    def payload(self):
        return {
            "service": "plugins",
            "code": self.code,
            "stage": self.stage,
            "cause": self.cause,
        }


def _command(
    python,
    base,
    module,
    state,
    private,
    permissions,
    read_paths=(),
    writable_state=True,
):
    bootstrap = Path(__file__).with_name("backend_bootstrap.py").resolve()
    network = Permission.NETWORK in permissions
    spawn = Permission.SUBPROCESS in permissions
    if sys.platform == "darwin":
        # Only these interpreter, dependency and system library trees are visible.
        reads = [
            base,
            python.parent.parent,
            private,
            state,
            "/System",
            "/usr/lib",
            "/usr/share",
            "/Library/Apple",
            "/dev/null",
            "/dev/urandom",
            "/dev/random",
            bootstrap,
            *read_paths,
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
        ]
        for path in reads:
            rules.append(f"(allow file-read* (subpath {json.dumps(str(path))}))")
        for path in (private, state) if writable_state else (private,):
            rules.append(f"(allow file-write* (subpath {json.dumps(str(path))}))")
        rules.append(
            f"(allow process-exec (literal {json.dumps(str(python.resolve()))}))"
        )
        if spawn:
            rules.extend(
                [
                    "(allow process-fork)",
                    '(allow file-read* (subpath "/bin") (subpath "/usr/bin"))',
                    f"(allow process-exec (subpath {json.dumps(str(python.parent.parent))}))",
                    '(allow process-exec (subpath "/usr/bin") (subpath "/bin"))',
                ]
            )
        if network:
            rules.append("(allow network-outbound)")
        return [
            "/usr/bin/sandbox-exec",
            "-p",
            "\n".join(rules),
            str(python),
            "-I",
            "-S",
            "-B",
            str(bootstrap),
            module,
            str(python.parent.parent),
            str(int(spawn)),
            str(int(network)),
        ]
    if sys.platform != "linux" or not Path("/usr/bin/bwrap").is_file():
        raise BackendRefused("plugin_sandbox_unavailable", "launch", "unsupported_host")
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    if network:
        command += ["--share-net"]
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
        "/bootstrap.py",
        module,
        str(python.parent.parent),
        str(int(spawn)),
        str(int(network)),
    ]
    return command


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
):
    """Run one sandboxed dispatch.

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
    encoded = json.dumps(request, allow_nan=False).encode()
    if len(encoded) > _MAX_BYTES:
        raise BackendRefused("plugin_request_invalid", "encode", "request_size")
    state = state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pack-") as directory:
        private = Path(directory).resolve()
        environment = {
            "HOME": str(private),
            "TMPDIR": str(private),
            "XDG_CACHE_HOME": str(private),
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
        }
        command = _command(
            python.absolute(),
            base.resolve(),
            module,
            state,
            private,
            permissions,
            read_paths,
            writable_state,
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
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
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
            "plugin_backend_refused", "backend", code if safe else "worker_refusal"
        )
    if raw:
        return bytes(data)
    if set(reply) != {"version", "result"} or not isinstance(reply["result"], dict):
        raise BackendRefused("plugin_output_invalid", "decode", "envelope")
    return reply["result"]
