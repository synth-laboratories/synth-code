"""Forward a port from a remote job with host-qualified Rex custody."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

from .limits import LIMITS
from .research_jobs import IDENTIFIER, encode
from .rex_view import RexJobRefused, _native_job_runner

_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_BINDING_FILES = ("rex-intent.json", "rex-block.json")


def _remote_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (
        path.root != "/"
        or not path.name
        or ".." in path.parts
        or str(path) != value
        or any(ch in "*?[]\\" or not ch.isprintable() for ch in value)
    ):
        raise RexJobRefused("rex_job_binding_invalid", "remote-tunnel")
    return path


def _copy_binding(
    server: str, session: str, remote: PurePosixPath, local: Path
) -> None:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"REX_SERVER", "REX_BLOCK"}
    }
    try:
        subprocess.run(
            [
                "rex",
                "--autostart=false",
                "-S",
                server,
                "cp",
                "-s",
                session,
                "--",
                ":" + str(remote),
                str(local),
            ],
            env=environment,
            check=True,
            timeout=LIMITS.rex_remote_copy_timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        raise RexJobRefused("rex_job_route_timeout", "remote-tunnel") from error
    except subprocess.CalledProcessError as error:
        raise RexJobRefused("rex_job_binding_unavailable", "remote-tunnel") from error
    except OSError as error:
        raise RexJobRefused("rex_job_unavailable", "remote-tunnel") from error
    if not local.is_file() or local.is_symlink() or local.stat().st_size > 4096:
        raise RexJobRefused("rex_job_binding_invalid", "remote-tunnel")


def remote_tunnel(
    run: str,
    *,
    server: str,
    session: str,
    block: str,
    operation: str,
    remote_state: str,
    remote_workspace: str,
):
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", run)
        or not IDENTIFIER.fullmatch(operation)
        or not re.fullmatch(rf"session:{_ID}", session)
        or not re.fullmatch(rf"block:{_ID}", block)
        or not server
        or len(server) > 512
        or any(not ch.isprintable() for ch in server)
    ):
        raise RexJobRefused("rex_job_binding_invalid", "remote-tunnel")
    state = _remote_path(remote_state)
    workspace = _remote_path(remote_workspace)
    identity = hashlib.sha256(encode((run, str(workspace), operation))).hexdigest()
    remote = state / "research-jobs" / identity
    native = _native_job_runner(None)
    with tempfile.TemporaryDirectory(prefix="rex-job-route-") as directory:
        stage = Path(directory)
        # Refuse a mismatched anchor before asking the server to read any files.
        routed = native("remote-anchor", stage, server, session, block)
        for name in _BINDING_FILES:
            _copy_binding(server, session, remote / name, stage / name)
        target = native(
            "remote-target", stage, server, session, block, routed["instance_id"]
        )["block_id"]
        command = ["rex", "--autostart=false", "-S", server]
        ports = _block_read(command, session, target, "ports")
        if not isinstance(ports.get("status"), str):
            raise RexJobRefused("rex_job_route_unavailable", "remote-tunnel")
        if ports["status"] != "unsupported":
            native(
                "remote-tunnel", stage, server, session, block, routed["instance_id"]
            )
            return
        _copy_binding(
            server, session, remote / "rex-ports.json", stage / "rex-ports.json"
        )
        try:
            receipt = json.loads((stage / "rex-ports.json").read_bytes())
        except (OSError, ValueError) as error:
            raise RexJobRefused("rex_job_port_unverified", "remote-tunnel") from error
        process = _block_read(command, session, target, "process")
        port = _owned_port(receipt, process, identity)
        confirmed = native(
            "remote-target", stage, server, session, block, routed["instance_id"]
        )
        if confirmed["block_id"] != target:
            raise RexJobRefused("rex_job_port_unverified", "remote-tunnel")
        status = subprocess.run(
            [
                *command,
                "forward",
                "open",
                "-s",
                session,
                "--bind",
                "127.0.0.1",
                "--url-only",
                f"127.0.0.1:{port}",
            ],
            env=_environment(),
            check=False,
        )
        if status.returncode:
            raise RexJobRefused("rex_job_forward_ended", "remote-tunnel")


def _environment():
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"REX_SERVER", "REX_BLOCK"}
    }


def _block_read(command, session, block, method):
    try:
        result = json.loads(
            subprocess.check_output(
                [*command, "block", "call", "-s", session, "-b", block, method, "{}"],
                env=_environment(),
                timeout=LIMITS.rex_remote_block_call_timeout_seconds,
            )
        )
    except ValueError as error:
        raise RexJobRefused(
            "rex_job_reply_invalid", "remote-tunnel", cause="invalid_json"
        ) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise RexJobRefused(
            "rex_job_route_unavailable", "remote-tunnel", cause=type(error).__name__
        ) from error
    if not isinstance(result, dict):
        raise RexJobRefused(
            "rex_job_reply_invalid", "remote-tunnel", cause="expected_object"
        )
    return result


def _owned_port(receipt, process, identity):
    if not isinstance(receipt, dict) or not isinstance(process, dict):
        raise RexJobRefused("rex_job_port_unverified", "remote-tunnel")
    ports = receipt.get("ports")
    observed = receipt.get("observed_at_ns")
    foreground = process.get("foreground") or {}
    if (
        receipt.get("job") != identity
        or process.get("last_exit") is not None
        or type(receipt.get("worker_pid")) is not int
        or receipt["worker_pid"] <= 0
        or not isinstance(foreground, dict)
        or type(foreground.get("pid")) is not int
        or foreground.get("pid") != receipt["worker_pid"]
        or type(receipt.get("listener_pid")) is not int
        or receipt["listener_pid"] <= 0
        or type(observed) is not int
        or abs(time.time_ns() - observed) > 5_000_000_000
        or not isinstance(ports, list)
        or len(ports) != 1
        or type(ports[0]) is not int
        or not 1 <= ports[0] <= 65535
    ):
        raise RexJobRefused("rex_job_port_unverified", "remote-tunnel")
    return ports[0]
