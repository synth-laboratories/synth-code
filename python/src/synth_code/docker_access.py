"""Resolve and check the host's Docker for one owner-approved launch (SYN-6431).

A pack that declares ``Permission.DOCKER`` gets the Docker CLI and daemon socket only
in the spawn of an approved ``hillclimb_launch``; the host resolves both here, before
any grant is minted, and refuses ``docker_unavailable`` with a typed cause when Docker
cannot be reached. The resolution runs on the host, outside any pack sandbox.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from enum import StrEnum
from pathlib import Path

from synth_code_plugins._sdk.backend_process import BackendRefused, DockerAccess

from .limits import LIMITS

__all__ = ["REFUSAL_CODE", "Cause", "require_image", "resolve"]

REFUSAL_CODE = "docker_unavailable"
_UNIX_SCHEME = "unix://"
_PROBE_SECONDS = LIMITS.docker_probe_seconds
_DETAIL_CHARS = LIMITS.docker_refusal_detail_chars_max


class Cause(StrEnum):
    CLI_ABSENT = "cli_absent"
    CONTEXT_UNREADABLE = "context_unreadable"
    ENDPOINT_NOT_UNIX = "endpoint_not_unix"
    SOCKET_ABSENT = "socket_absent"
    DAEMON_UNREACHABLE = "daemon_unreachable"


def _refuse(cause: Cause, detail: str | None = None) -> BackendRefused:
    text = " ".join((detail or "").split())[:_DETAIL_CHARS] or None
    return BackendRefused(REFUSAL_CODE, "preflight", cause.value, text)


def _docker(cli: Path, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(cli), *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_PROBE_SECONDS,
        check=False,
    )


def _named_cli(found: Path) -> Path:
    """The last link named ``docker`` on the symlink chain from ``found``, in a real directory.

    Docker Desktop and OrbStack ship ``docker`` as a symlink to a multi-call binary
    (``docker-tools``) that dispatches on argv0, so the CLI must run under a path whose
    basename is still ``docker``; only its directory is resolved.
    """
    named, hop, seen = found, found, set()
    while hop.is_symlink() and hop not in seen:  # a link loop ends the walk; run then refuses it
        seen.add(hop)
        hop = hop.parent / hop.readlink()
        if hop.name == found.name:
            named = hop
    return named.parent.resolve() / named.name


def resolve(which=shutil.which, run=_docker) -> DockerAccess:
    """The CLI path, its real executable and daemon socket of the host's current Docker context.

    ``cli`` keeps the basename ``docker`` (it is the argv0 every run uses); ``executable``
    is its real file, which the pack sandbox must also admit.

    Refuses ``docker_unavailable`` (stage ``preflight``) when the CLI is absent, the
    context endpoint is unreadable or not a Unix socket, the socket is missing, or the
    daemon does not answer ``docker version``.
    """
    found = which("docker")
    if found is None:
        raise _refuse(Cause.CLI_ABSENT, "docker is not on the host PATH")
    cli = _named_cli(Path(found))
    try:
        context = run(cli, "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _refuse(Cause.CONTEXT_UNREADABLE, type(error).__name__) from error
    endpoint = context.stdout.strip()
    if context.returncode != 0 or not endpoint:
        raise _refuse(Cause.CONTEXT_UNREADABLE, context.stderr)
    if not endpoint.startswith(_UNIX_SCHEME):
        raise _refuse(Cause.ENDPOINT_NOT_UNIX, endpoint)
    socket = Path(endpoint.removeprefix(_UNIX_SCHEME)).resolve()
    try:
        is_socket = stat.S_ISSOCK(os.stat(socket).st_mode)
    except OSError:
        is_socket = False
    if not is_socket:
        raise _refuse(Cause.SOCKET_ABSENT, str(socket))
    try:
        version = run(
            cli, "--host", _UNIX_SCHEME + str(socket), "version", "--format", "{{.Server.Version}}"
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _refuse(Cause.DAEMON_UNREACHABLE, type(error).__name__) from error
    if version.returncode != 0 or not version.stdout.strip():
        raise _refuse(Cause.DAEMON_UNREACHABLE, version.stderr)
    return DockerAccess(cli=cli, executable=cli.resolve(), socket=socket)


def require_image(access: DockerAccess, image_tag: str, image_id: str, *, run=_docker) -> None:
    """Read one locally cached image ID from the exact approved launch daemon."""
    try:
        inspected = run(
            access.cli, "--host", _UNIX_SCHEME + str(access.socket),
            "image", "inspect", "--format", "{{.Id}}", "--", image_tag,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise _refuse(Cause.DAEMON_UNREACHABLE, type(error).__name__) from error
    if inspected.returncode != 0:
        raise BackendRefused(
            "hillclimb_ar_docker_image_unavailable", "preflight", "local_image_required", image_tag
        )
    if inspected.stdout.strip() != image_id:
        raise BackendRefused(
            "hillclimb_ar_docker_image_changed", "preflight", "approved_image_digest_required", image_tag
        )
