"""Rex API 37+ remote session routing, port/URL forwarding, audio CLI & plugin hot restart."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from .limits import LIMITS
from .research_jobs import IDENTIFIER, encode
from .rex_client_ops import RexApiCaller, RexClientError, call_rex_api
from .rex_protocol import OSC7577_TOKEN_ENV
from .rex_view import RexJobRefused, _native_job_runner

__all__ = [
    "ALLOWED_FORWARD_SCHEMES",
    "AUDIO_RECEIPT_SCHEMA",
    "FORWARD_RECEIPT_SCHEMA",
    "PLUGIN_RESTART_RECEIPT_SCHEMA",
    "REMOTE_RECEIPT_SCHEMA",
    "AudioPrivacyPolicy",
    "CommandResult",
    "CommandRunner",
    "ForwardEntry",
    "ForwardReceipt",
    "LocalForwardSpec",
    "MicrophoneStatus",
    "PluginHealthCheck",
    "PluginRestartDiagnostics",
    "PluginRestartResult",
    "RemoteForwardSpec",
    "RemoteReceiptLog",
    "RemoteRuntimeReceipt",
    "RemoteSessionRouter",
    "RexAudioAdapter",
    "RexForwardManager",
    "RexPluginRestartClient",
    "RexRemoteError",
    "SpeakerStatus",
    "remote_tunnel",
    "restart_block_plugin",
    "validate_audio_cue",
    "validate_block_id",
    "validate_forward_id",
    "validate_forward_url",
    "validate_host",
    "validate_plugin_name",
    "validate_port",
    "validate_server_target",
    "validate_session_id",
    "validate_unix_socket_path",
]

_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_BINDING_FILES = ("rex-intent.json", "rex-block.json")

REMOTE_RECEIPT_SCHEMA = "synth-code.rex-remote-receipt.v1"
FORWARD_RECEIPT_SCHEMA = "synth-code.rex-forward-receipt.v1"
AUDIO_RECEIPT_SCHEMA = "synth-code.rex-audio-receipt.v1"
PLUGIN_RESTART_RECEIPT_SCHEMA = "synth-code.rex-plugin-restart-receipt.v1"

ALLOWED_FORWARD_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "ws", "wss", "postgres", "postgresql", "redis", "tcp"}
)
_VIEW_PURPOSES: frozenset[str] = frozenset({"synth_code", "glyph", "experiment"})
_SAFE_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
_PREF_SUFFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_FORWARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PLUGIN_NAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?)*$"
)
_AUDIO_CUE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SHELL_META_CHARS = frozenset(";|&$`><*?[]\\!\"'(){}")
_REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "password",
        "secret",
        "authorization",
        "api_key",
        "raw_audio",
        "audio_bytes",
        "pcm",
        "samples",
        "wav",
        "audio_data",
    }
)
_KNOWN_MIC_PERMISSIONS: frozenset[str] = frozenset(
    {"granted", "denied", "not_determined", "restricted", "unavailable", "unknown"}
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in value)


def _scrub_receipt_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _REDACTED_KEYS:
                cleaned[key_str] = "<redacted>"
            else:
                cleaned[key_str] = _scrub_receipt_value(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_scrub_receipt_value(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<binary-omitted>"
    return value


class RexRemoteError(RuntimeError):
    """Fail-closed typed error for Rex API 37+ remote routing, forwarding, audio & restart."""

    def __init__(
        self,
        code: str,
        stage: str,
        detail: str,
        *,
        status: int | None = None,
        receipt: Mapping[str, Any] | None = None,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.status = status
        self.receipt = dict(receipt) if receipt is not None else None
        self.diagnostics = dict(diagnostics) if diagnostics is not None else None

    def payload(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "service": "rex",
            "stage": self.stage,
            "code": self.code,
            "detail": str(self),
        }
        if self.status is not None:
            result["status"] = self.status
        if self.receipt is not None:
            result["receipt"] = dict(self.receipt)
        if self.diagnostics is not None:
            result["diagnostics"] = dict(self.diagnostics)
        return result


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Result of executing a Rex CLI subprocess without shell interpolation."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], Mapping[str, str], float], CommandResult]


def _default_command_runner(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> CommandResult:
    completed = subprocess.run(
        list(argv),
        env=dict(env),
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


class RemoteReceiptLog:
    """Bounded, redacted receipt log for remote routing, forwarding, audio & restart operations."""

    def __init__(self, *, path: Path | None = None, max_entries: int = 256) -> None:
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("max_entries must be a positive integer")
        self._path = Path(path) if path is not None else None
        self._max_entries = max_entries
        self._entries: list[dict[str, Any]] = []
        self._sequence = 0

    @property
    def path(self) -> Path | None:
        return self._path

    def record(
        self,
        schema: str,
        event: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        self._sequence += 1
        entry: dict[str, Any] = {
            "schema": schema,
            "sequence": self._sequence,
            "timestamp_utc": _utc_now_iso(),
            "event": event,
            **_scrub_receipt_value(dict(payload)),
        }
        self._entries.append(entry)
        if len(self._entries) > self._max_entries:
            del self._entries[: len(self._entries) - self._max_entries]
        if self._path is not None:
            self._append_file(entry)
        return dict(entry)

    def _append_file(self, entry: Mapping[str, Any]) -> None:
        assert self._path is not None
        parent = self._path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            info = os.lstat(self._path)
        except FileNotFoundError:
            info = None
        if info is not None and (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)):
            raise RexRemoteError(
                "unsafe_receipt_path",
                "receipt",
                "Receipt log path must be a regular file, not a symlink.",
            )
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(self._path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            line = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            os.write(fd, line)
        finally:
            os.close(fd)

    def entries(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(item) for item in self._entries)


# ---------------------------------------------------------------- validators


def validate_server_target(server: object) -> str:
    """Validate a Rex remote server label or address (no whitespace, control chars, or leading '-')."""
    if type(server) is not str or not server or len(server) > 512:
        raise ValueError("server must be a non-empty string (<= 512 chars)")
    if (
        server.startswith("-")
        or any(ch.isspace() for ch in server)
        or _has_control_chars(server)
        or any(ch in _SHELL_META_CHARS for ch in server)
    ):
        raise ValueError("server contains disallowed characters or starts with '-'")
    return server


def validate_session_id(session_id: object) -> str:
    """Validate an explicit ``session:<id>`` identifier."""
    if type(session_id) is not str or not session_id.startswith("session:"):
        raise ValueError("session_id must be a session:<id> string")
    suffix = session_id.removeprefix("session:")
    if not _PREF_SUFFIX_RE.fullmatch(suffix):
        raise ValueError("session_id suffix contains invalid characters")
    return session_id


def validate_block_id(block_id: object) -> str:
    """Validate an explicit ``block:<id>`` identifier."""
    if type(block_id) is not str or not block_id.startswith("block:"):
        raise ValueError("block_id must be a block:<id> string")
    suffix = block_id.removeprefix("block:")
    if not _PREF_SUFFIX_RE.fullmatch(suffix):
        raise ValueError("block_id suffix contains invalid characters")
    return block_id


def validate_host(host: object, *, allow_wildcard: bool = False) -> str:
    """Validate a bind or target host (IPv4, IPv6, RFC-1123 hostname, or optional '*')."""
    if type(host) is not str or not host or len(host) > 255:
        raise ValueError("host must be a non-empty string")
    if allow_wildcard and host == "*":
        return host
    if any(ch.isspace() for ch in host) or _has_control_chars(host) or host.startswith("-"):
        raise ValueError("host contains disallowed whitespace, control chars, or leading '-'")
    candidate = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        ip = None
    if ip is not None:
        return f"[{ip}]" if ip.version == 6 else str(ip)
    if not _SAFE_HOSTNAME_RE.fullmatch(host):
        raise ValueError(f"Invalid hostname: {host!r}")
    return host


def validate_port(port: object, *, allow_ephemeral: bool = False) -> int:
    """Validate a TCP port integer (strictly rejecting booleans)."""
    if type(port) is not int:
        raise ValueError("port must be an integer")
    minimum = 0 if allow_ephemeral else 1
    if not minimum <= port <= 65535:
        raise ValueError(f"port must be between {minimum} and 65535")
    return port


def validate_forward_url(url: object) -> str:
    """Validate a forwarding target URL (safe scheme, valid host/port, no embedded credentials)."""
    if type(url) is not str or not url or len(url) > 1024:
        raise ValueError("url must be a non-empty string (<= 1024 chars)")
    if (
        url.startswith("-")
        or any(ch.isspace() for ch in url)
        or _has_control_chars(url)
    ):
        raise ValueError("url must not start with '-' or contain whitespace/control characters")
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_FORWARD_SCHEMES:
        allowed = ", ".join(sorted(ALLOWED_FORWARD_SCHEMES))
        raise ValueError(f"Unsupported forward URL scheme {parsed.scheme!r}; allowed: {allowed}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Forward URL must not contain embedded userinfo credentials")
    if not parsed.hostname:
        raise ValueError("Forward URL must include a valid host")
    validate_host(parsed.hostname)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Forward URL contains an invalid port") from exc
    if port is not None:
        validate_port(port)
    return url


def validate_unix_socket_path(path: object, *, allow_tilde: bool = False) -> str:
    """Validate a Unix socket path for ``rex forward`` (no colons, traversal, or shell chars)."""
    if type(path) is not str or not path or len(path) > 256:
        raise ValueError("socket path must be a non-empty string (<= 256 chars)")
    if (
        path.startswith("-")
        or ":" in path
        or "/" not in path
        or any(ch.isspace() for ch in path)
        or _has_control_chars(path)
        or any(ch in _SHELL_META_CHARS for ch in path)
    ):
        raise ValueError("socket path contains disallowed characters or missing '/'")
    if path.startswith("~/"):
        if not allow_tilde:
            raise ValueError("socket path must be an absolute path")
        pure = PurePosixPath(path[2:])
        if not pure.parts or ".." in pure.parts:
            raise ValueError("socket path must not contain '..' traversal")
        return path
    pure = PurePosixPath(path)
    if pure.root != "/" or not pure.name or ".." in pure.parts or str(pure) != path:
        raise ValueError("socket path must be a normalized absolute path without '..'")
    return path


def validate_forward_id(forward_id: object) -> str:
    """Validate a Rex forward identifier returned by ``rex forward ls``."""
    if type(forward_id) is not str or not _FORWARD_ID_RE.fullmatch(forward_id):
        raise ValueError(f"Invalid Rex forward identifier: {forward_id!r}")
    return forward_id


def validate_plugin_name(plugin: object) -> str:
    """Validate a Rex block-plugin name (reverse-DNS or safe lowercase plugin identifier)."""
    if type(plugin) is not str or not plugin or len(plugin) > 128:
        raise ValueError("plugin name must be a non-empty string (<= 128 chars)")
    if not _PLUGIN_NAME_RE.fullmatch(plugin):
        raise ValueError(
            "plugin name must be lowercase alphanumeric/hyphen/underscore segments separated by '.'"
        )
    return plugin


def validate_audio_cue(cue: object) -> str:
    """Validate a built-in speaker cue identifier (no paths or raw audio buffers)."""
    if type(cue) is not str or not _AUDIO_CUE_RE.fullmatch(cue):
        raise ValueError(f"Invalid speaker cue name: {cue!r}")
    return cue


# ---------------------------------------------------------------- existing remote_tunnel (preserved)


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
        if key not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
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
        if key not in {"REX_SERVER", "REX_BLOCK", OSC7577_TOKEN_ENV}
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


# ---------------------------------------------------------------- 1. Remote session routing


@dataclass(frozen=True, slots=True)
class RemoteRuntimeReceipt:
    """Explicit receipt for every remote Rex session routing decision or lifecycle transition."""

    sequence: int
    timestamp_utc: str
    event: str
    transport: str
    server: str | None
    session_id: str | None
    block_id: str | None
    action: str | None
    ok: bool
    code: str | None = None
    detail: str | None = None
    schema: str = REMOTE_RECEIPT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "sequence": self.sequence,
            "timestamp_utc": self.timestamp_utc,
            "event": self.event,
            "transport": self.transport,
            "server": self.server,
            "session_id": self.session_id,
            "block_id": self.block_id,
            "action": self.action,
            "ok": self.ok,
            "code": self.code,
            "detail": self.detail,
        }


class RemoteSessionRouter:
    """Fail-closed policy & receipt tracker for Rex API 37+ ``rex.exec.session`` routing."""

    def __init__(self, *, receipt_log: RemoteReceiptLog | None = None) -> None:
        self._enabled = False
        self._approved_servers: set[str] = set()
        self._revoked_servers: dict[str, str] = {}
        self._disconnected_servers: dict[str, str] = {}
        self._receipt_log = receipt_log if receipt_log is not None else RemoteReceiptLog()
        self._receipts: list[RemoteRuntimeReceipt] = []

    def _emit(
        self,
        *,
        event: str,
        transport: str,
        server: str | None,
        session_id: str | None = None,
        block_id: str | None = None,
        action: str | None = None,
        ok: bool,
        code: str | None = None,
        detail: str | None = None,
    ) -> RemoteRuntimeReceipt:
        raw = self._receipt_log.record(
            REMOTE_RECEIPT_SCHEMA,
            event,
            {
                "transport": transport,
                "server": server,
                "session_id": session_id,
                "block_id": block_id,
                "action": action,
                "ok": ok,
                "code": code,
                "detail": detail,
            },
        )
        receipt = RemoteRuntimeReceipt(
            sequence=raw["sequence"],
            timestamp_utc=raw["timestamp_utc"],
            event=event,
            transport=transport,
            server=server,
            session_id=session_id,
            block_id=block_id,
            action=action,
            ok=ok,
            code=code,
            detail=detail,
        )
        self._receipts.append(receipt)
        return receipt

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def receipts(self) -> tuple[RemoteRuntimeReceipt, ...]:
        return tuple(self._receipts)

    def authorize(self, server: str) -> RemoteRuntimeReceipt:
        """Explicitly opt in and authorize a specific remote Rex server."""
        validated = validate_server_target(server)
        self._enabled = True
        self._approved_servers.add(validated)
        self._revoked_servers.pop(validated, None)
        self._disconnected_servers.pop(validated, None)
        return self._emit(
            event="authorized",
            transport="rex.exec.session",
            server=validated,
            ok=True,
        )

    def revoke(self, server: str, *, reason: str = "revoked") -> RemoteRuntimeReceipt:
        """Revoke remote routing for a server so future remote requests fail closed."""
        validated = validate_server_target(server)
        why = reason.strip() if isinstance(reason, str) and reason.strip() else "revoked"
        self._approved_servers.discard(validated)
        self._revoked_servers[validated] = why
        return self._emit(
            event="revoked",
            transport="rex.exec.session",
            server=validated,
            ok=True,
            code="remote_routing_revoked",
            detail=why,
        )

    def mark_disconnected(
        self, server: str, *, reason: str = "disconnected"
    ) -> RemoteRuntimeReceipt:
        """Record a remote server disconnect so traffic halts until explicitly re-authorized."""
        validated = validate_server_target(server)
        why = reason.strip() if isinstance(reason, str) and reason.strip() else "disconnected"
        self._disconnected_servers[validated] = why
        return self._emit(
            event="disconnected",
            transport="rex.exec.session",
            server=validated,
            ok=True,
            code="remote_session_disconnected",
            detail=why,
        )

    def disable(self) -> RemoteRuntimeReceipt:
        """Disable remote routing globally and return to local-only fail-closed mode."""
        self._enabled = False
        self._approved_servers.clear()
        return self._emit(
            event="disabled",
            transport="local",
            server=None,
            ok=True,
        )

    def status(self, server: str | None = None) -> dict[str, Any]:
        """Inspect remote routing policy state for one server or overall."""
        if server is not None:
            validated = validate_server_target(server)
            revoked_reason = self._revoked_servers.get(validated)
            disconnected_reason = self._disconnected_servers.get(validated)
            approved = self._enabled and validated in self._approved_servers
            return {
                "schema": REMOTE_RECEIPT_SCHEMA,
                "server": validated,
                "enabled": self._enabled,
                "approved": approved,
                "revoked": revoked_reason is not None,
                "revoked_reason": revoked_reason,
                "disconnected": disconnected_reason is not None,
                "disconnected_reason": disconnected_reason,
                "routable": (
                    approved
                    and revoked_reason is None
                    and disconnected_reason is None
                ),
                "receipt_count": len(self._receipts),
            }
        return {
            "schema": REMOTE_RECEIPT_SCHEMA,
            "enabled": self._enabled,
            "approved_servers": sorted(self._approved_servers),
            "revoked_servers": sorted(self._revoked_servers),
            "disconnected_servers": sorted(self._disconnected_servers),
            "receipt_count": len(self._receipts),
        }

    def check_route(
        self,
        *,
        server: str | None,
        session_id: str,
        block_id: str,
        action: str | None = None,
    ) -> RemoteRuntimeReceipt:
        """Authorize a local or remote session route and return its explicit runtime receipt."""
        validated_session = validate_session_id(session_id)
        validated_block = validate_block_id(block_id)
        if server is None or server == "":
            return self._emit(
                event="routed",
                transport="local",
                server=None,
                session_id=validated_session,
                block_id=validated_block,
                action=action,
                ok=True,
            )
        validated_server = validate_server_target(server)
        if validated_server in self._revoked_servers:
            reason = self._revoked_servers[validated_server]
            detail = (
                f"Remote Rex session routing for {validated_server} has been revoked ({reason})."
            )
            receipt = self._emit(
                event="refused",
                transport="rex.exec.session",
                server=validated_server,
                session_id=validated_session,
                block_id=validated_block,
                action=action,
                ok=False,
                code="remote_routing_revoked",
                detail=detail,
            )
            raise RexRemoteError(
                "remote_routing_revoked",
                "remote_route",
                detail,
                receipt=receipt.to_dict(),
            )
        if validated_server in self._disconnected_servers:
            reason = self._disconnected_servers[validated_server]
            detail = (
                f"Remote Rex session for {validated_server} is disconnected ({reason}); "
                "re-authorize after reconnecting."
            )
            receipt = self._emit(
                event="refused",
                transport="rex.exec.session",
                server=validated_server,
                session_id=validated_session,
                block_id=validated_block,
                action=action,
                ok=False,
                code="remote_session_disconnected",
                detail=detail,
            )
            raise RexRemoteError(
                "remote_session_disconnected",
                "remote_route",
                detail,
                receipt=receipt.to_dict(),
            )
        if not self._enabled or validated_server not in self._approved_servers:
            detail = (
                f"Remote Rex session routing is disabled or {validated_server} is not approved; "
                "explicitly authorize the server before routing."
            )
            receipt = self._emit(
                event="refused",
                transport="rex.exec.session",
                server=validated_server,
                session_id=validated_session,
                block_id=validated_block,
                action=action,
                ok=False,
                code="remote_routing_denied",
                detail=detail,
            )
            raise RexRemoteError(
                "remote_routing_denied",
                "remote_route",
                detail,
                receipt=receipt.to_dict(),
            )
        return self._emit(
            event="routed",
            transport="rex.exec.session",
            server=validated_server,
            session_id=validated_session,
            block_id=validated_block,
            action=action,
            ok=True,
        )

    def build_lua_args(
        self,
        *,
        server: str,
        token: str | None = None,
    ) -> dict[str, Any]:
        """Build explicit ``rex do --args`` payload for ``synth_code.lua`` remote routing."""
        validated_server = validate_server_target(server)
        if validated_server in self._revoked_servers:
            raise RexRemoteError(
                "remote_routing_revoked",
                "remote_route",
                f"Cannot build Lua remote args for revoked server {validated_server}.",
            )
        if validated_server in self._disconnected_servers:
            raise RexRemoteError(
                "remote_session_disconnected",
                "remote_route",
                f"Cannot build Lua remote args for disconnected server {validated_server}.",
            )
        if not self._enabled or validated_server not in self._approved_servers:
            raise RexRemoteError(
                "remote_routing_denied",
                "remote_route",
                f"Remote routing is not authorized for server {validated_server}.",
            )
        args: dict[str, Any] = {
            "allow_remote": True,
            "remote_server": validated_server,
            "approved_servers": {validated_server: True},
        }
        if token is not None:
            if type(token) is not str or not token or _has_control_chars(token):
                raise ValueError("token must be a non-empty string without control characters")
            args["token"] = token
        return args


# ---------------------------------------------------------------- 2. Port/URL forwarding (`rex forward`)


@dataclass(frozen=True, slots=True)
class LocalForwardSpec:
    """Typed ``-L`` forward specification (local listener -> server-reachable target)."""

    listen_port: int | None = None
    listen_bind: str = "127.0.0.1"
    target_host: str = "127.0.0.1"
    target_port: int | None = None
    local_socket: str | None = None
    remote_socket: str | None = None

    def render_spec(self) -> str:
        if self.local_socket is not None:
            if self.listen_port is not None:
                raise ValueError("Specify either listen_port or local_socket, not both")
            left = validate_unix_socket_path(self.local_socket, allow_tilde=True)
        else:
            if self.listen_port is None:
                raise ValueError("LocalForwardSpec requires listen_port or local_socket")
            bind = validate_host(self.listen_bind, allow_wildcard=True)
            port = validate_port(self.listen_port, allow_ephemeral=True)
            left = f"{bind}:{port}"

        if self.remote_socket is not None:
            if self.target_port is not None:
                raise ValueError("Specify either target_port or remote_socket, not both")
            right = validate_unix_socket_path(self.remote_socket, allow_tilde=True)
        else:
            if self.target_port is None:
                raise ValueError("LocalForwardSpec requires target_port or remote_socket")
            host = validate_host(self.target_host)
            tport = validate_port(self.target_port)
            right = f"{host}:{tport}"
        return f"{left}:{right}"


@dataclass(frozen=True, slots=True)
class RemoteForwardSpec:
    """Typed ``-R`` forward specification (server listener -> client-reachable target)."""

    listen_port: int | None = None
    listen_bind: str = "127.0.0.1"
    target_host: str = "127.0.0.1"
    target_port: int | None = None
    remote_socket: str | None = None
    local_socket: str | None = None

    def render_spec(self) -> str:
        if self.remote_socket is not None:
            if self.listen_port is not None:
                raise ValueError("Specify either listen_port or remote_socket, not both")
            left = validate_unix_socket_path(self.remote_socket, allow_tilde=True)
        else:
            if self.listen_port is None:
                raise ValueError("RemoteForwardSpec requires listen_port or remote_socket")
            bind = validate_host(self.listen_bind, allow_wildcard=True)
            port = validate_port(self.listen_port, allow_ephemeral=True)
            left = f"{bind}:{port}"

        if self.local_socket is not None:
            if self.target_port is not None:
                raise ValueError("Specify either target_port or local_socket, not both")
            right = validate_unix_socket_path(self.local_socket, allow_tilde=True)
        else:
            if self.target_port is None:
                raise ValueError("RemoteForwardSpec requires target_port or local_socket")
            host = validate_host(self.target_host)
            tport = validate_port(self.target_port)
            right = f"{host}:{tport}"
        return f"{left}:{right}"


@dataclass(frozen=True, slots=True)
class ForwardEntry:
    """Typed representation of an active or orphaned Rex forward from ``rex forward ls --json``."""

    forward_id: str
    direction: str
    listen: str
    connect: str
    state: str
    session_id: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "forward_id": self.forward_id,
            "direction": self.direction,
            "listen": self.listen,
            "connect": self.connect,
            "state": self.state,
            "session_id": self.session_id,
        }


@dataclass(frozen=True, slots=True)
class ForwardReceipt:
    """Logged receipt for a ``rex forward`` operation."""

    sequence: int
    timestamp_utc: str
    subcommand: str
    argv: tuple[str, ...]
    server: str | None
    session_id: str | None
    ok: bool
    forwarded_url: str | None = None
    purpose: str | None = None
    closed_ids: tuple[str, ...] = ()
    detail: str | None = None
    schema: str = FORWARD_RECEIPT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "sequence": self.sequence,
            "timestamp_utc": self.timestamp_utc,
            "subcommand": self.subcommand,
            "argv": list(self.argv),
            "server": self.server,
            "session_id": self.session_id,
            "ok": self.ok,
            "forwarded_url": self.forwarded_url,
            "purpose": self.purpose,
            "closed_ids": list(self.closed_ids),
            "detail": self.detail,
        }


class RexForwardManager:
    """Typed, shell-free manager for ``rex forward`` (new, open, share, ssh-agent, list, close)."""

    def __init__(
        self,
        *,
        rex_bin: str = "rex",
        default_server: str | None = None,
        default_session: str | None = None,
        runner: CommandRunner | None = None,
        receipt_log: RemoteReceiptLog | None = None,
        default_timeout: float | None = None,
    ) -> None:
        if type(rex_bin) is not str or not rex_bin or _has_control_chars(rex_bin):
            raise ValueError("rex_bin must be a non-empty executable name or path")
        self._rex_bin = rex_bin
        self._default_server = (
            validate_server_target(default_server) if default_server is not None else None
        )
        self._default_session = (
            validate_session_id(default_session) if default_session is not None else None
        )
        self._runner = runner if runner is not None else _default_command_runner
        self._receipt_log = receipt_log if receipt_log is not None else RemoteReceiptLog()
        self._default_timeout = (
            float(LIMITS.rex_remote_copy_timeout_seconds)
            if default_timeout is None
            else float(default_timeout)
        )
        if self._default_timeout <= 0:
            raise ValueError("default_timeout must be positive")
        self._receipts: list[ForwardReceipt] = []

    @property
    def receipts(self) -> tuple[ForwardReceipt, ...]:
        return tuple(self._receipts)

    def _resolve_server(self, server: str | None) -> str | None:
        raw = self._default_server if server is None else server
        return validate_server_target(raw) if raw is not None else None

    def _resolve_session(self, session: str | None) -> str | None:
        raw = self._default_session if session is None else session
        return validate_session_id(raw) if raw is not None else None

    def _resolve_timeout(self, timeout: float | None) -> float:
        eff = self._default_timeout if timeout is None else float(timeout)
        if eff <= 0:
            raise ValueError("timeout must be positive")
        return eff

    def _base_argv(self, server: str | None) -> list[str]:
        argv = [self._rex_bin, "--autostart=false"]
        if server is not None:
            argv.extend(["-S", server])
        argv.append("forward")
        return argv

    def _run_cli(
        self,
        subcommand: str,
        argv: Sequence[str],
        *,
        timeout: float,
    ) -> CommandResult:
        try:
            return self._runner(tuple(argv), _environment(), timeout)
        except subprocess.TimeoutExpired as exc:
            raise RexRemoteError(
                "forward_timeout",
                f"forward.{subcommand}",
                f"rex forward {subcommand} timed out after {timeout:g}s.",
            ) from exc
        except OSError as exc:
            raise RexRemoteError(
                "rex_unavailable",
                f"forward.{subcommand}",
                f"Rex CLI unavailable for forward {subcommand}: {exc}",
            ) from exc

    def _record_receipt(
        self,
        *,
        subcommand: str,
        argv: Sequence[str],
        server: str | None,
        session_id: str | None,
        ok: bool,
        forwarded_url: str | None = None,
        purpose: str | None = None,
        closed_ids: Sequence[str] = (),
        detail: str | None = None,
    ) -> ForwardReceipt:
        raw = self._receipt_log.record(
            FORWARD_RECEIPT_SCHEMA,
            f"forward.{subcommand}",
            {
                "subcommand": subcommand,
                "argv": list(argv),
                "server": server,
                "session_id": session_id,
                "ok": ok,
                "forwarded_url": forwarded_url,
                "purpose": purpose,
                "closed_ids": list(closed_ids),
                "detail": detail,
            },
        )
        receipt = ForwardReceipt(
            sequence=raw["sequence"],
            timestamp_utc=raw["timestamp_utc"],
            subcommand=subcommand,
            argv=tuple(argv),
            server=server,
            session_id=session_id,
            ok=ok,
            forwarded_url=forwarded_url,
            purpose=purpose,
            closed_ids=tuple(closed_ids),
            detail=detail,
        )
        self._receipts.append(receipt)
        return receipt

    def build_new_argv(
        self,
        *,
        local: Sequence[LocalForwardSpec] = (),
        remote: Sequence[RemoteForwardSpec] = (),
        session: str | None = None,
        server: str | None = None,
    ) -> list[str]:
        """Build a validated argv list for ``rex forward new`` with zero shell interpolation."""
        if not local and not remote:
            raise ValueError("rex forward new requires at least one local (-L) or remote (-R) spec")
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "new"]
        if resolved_session is not None:
            argv.extend(["-s", resolved_session])
        for spec in local:
            if not isinstance(spec, LocalForwardSpec):
                raise TypeError("local entries must be LocalForwardSpec instances")
            argv.extend(["-L", spec.render_spec()])
        for spec in remote:
            if not isinstance(spec, RemoteForwardSpec):
                raise TypeError("remote entries must be RemoteForwardSpec instances")
            argv.extend(["-R", spec.render_spec()])
        return argv

    def new(
        self,
        *,
        local: Sequence[LocalForwardSpec] = (),
        remote: Sequence[RemoteForwardSpec] = (),
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
        purpose: str | None = None,
    ) -> ForwardReceipt:
        """Invoke ``rex forward new`` with validated ``-L`` / ``-R`` specifications."""
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = self.build_new_argv(
            local=local,
            remote=remote,
            session=resolved_session,
            server=resolved_server,
        )
        result = self._run_cli("new", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(result.stderr, f"rex forward new exited {result.returncode}")
            receipt = self._record_receipt(
                subcommand="new",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                purpose=purpose,
                detail=detail,
            )
            raise RexRemoteError("forward_failed", "forward.new", detail, receipt=receipt.to_dict())
        return self._record_receipt(
            subcommand="new",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
            purpose=purpose,
        )

    def build_open_argv(
        self,
        *,
        url: str | None = None,
        host: str | None = None,
        port: int | None = None,
        block_id: str | None = None,
        bind: str = "127.0.0.1",
        listen_port: int = 0,
        url_only: bool = True,
        session: str | None = None,
        server: str | None = None,
    ) -> list[str]:
        """Build a validated argv list for ``rex forward open``."""
        modes = sum(
            (
                url is not None,
                port is not None or host is not None,
                block_id is not None,
            )
        )
        if modes != 1:
            raise ValueError(
                "Specify exactly one target for forward open: url, host+port, or block_id"
            )
        if type(url_only) is not bool:
            raise ValueError("url_only must be a boolean")
        validated_bind = validate_host(bind, allow_wildcard=True)
        validated_listen_port = validate_port(listen_port, allow_ephemeral=True)
        if url is not None:
            target = validate_forward_url(url)
        elif block_id is not None:
            target = validate_block_id(block_id)
        else:
            validated_host = validate_host(host if host is not None else "127.0.0.1")
            validated_port = validate_port(port)
            target = f"{validated_host}:{validated_port}"

        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "open"]
        if resolved_session is not None:
            argv.extend(["-s", resolved_session])
        argv.extend(["--bind", validated_bind, "--port", str(validated_listen_port)])
        if url_only:
            argv.append("--url-only")
        argv.extend(["--", target])
        return argv

    def open(
        self,
        *,
        url: str | None = None,
        host: str | None = None,
        port: int | None = None,
        block_id: str | None = None,
        bind: str = "127.0.0.1",
        listen_port: int = 0,
        url_only: bool = True,
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
        purpose: str | None = None,
    ) -> ForwardReceipt:
        """Invoke ``rex forward open`` and return a receipt with the validated forwarded URL."""
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = self.build_open_argv(
            url=url,
            host=host,
            port=port,
            block_id=block_id,
            bind=bind,
            listen_port=listen_port,
            url_only=url_only,
            session=resolved_session,
            server=resolved_server,
        )
        result = self._run_cli("open", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(result.stderr, f"rex forward open exited {result.returncode}")
            receipt = self._record_receipt(
                subcommand="open",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                purpose=purpose,
                detail=detail,
            )
            raise RexRemoteError(
                "forward_open_failed", "forward.open", detail, receipt=receipt.to_dict()
            )
        forwarded_url: str | None = None
        first_line = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")
        if first_line:
            try:
                forwarded_url = validate_forward_url(first_line)
            except ValueError as exc:
                receipt = self._record_receipt(
                    subcommand="open",
                    argv=argv,
                    server=resolved_server,
                    session_id=resolved_session,
                    ok=False,
                    purpose=purpose,
                    detail=f"Invalid forwarded URL returned by Rex: {exc}",
                )
                raise RexRemoteError(
                    "invalid_forwarded_url",
                    "forward.open",
                    f"Rex forward open returned an invalid URL: {exc}",
                    receipt=receipt.to_dict(),
                ) from exc
        return self._record_receipt(
            subcommand="open",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
            forwarded_url=forwarded_url,
            purpose=purpose,
        )

    def open_view(
        self,
        *,
        view: str,
        port: int,
        host: str = "127.0.0.1",
        path: str = "/",
        scheme: str = "http",
        bind: str = "127.0.0.1",
        listen_port: int = 0,
        url_only: bool = True,
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
    ) -> ForwardReceipt:
        """Open a validated forwarded URL for a remote Synth Code, Glyph, or experiment view."""
        if type(view) is not str or view not in _VIEW_PURPOSES:
            allowed = ", ".join(sorted(_VIEW_PURPOSES))
            raise ValueError(f"view must be one of: {allowed}")
        if type(scheme) is not str or scheme.lower() not in {"http", "https"}:
            raise ValueError("view scheme must be 'http' or 'https'")
        if type(path) is not str or not path.startswith("/") or any(ch.isspace() for ch in path) or _has_control_chars(path):
            raise ValueError("view path must start with '/' and contain no whitespace/control chars")
        validated_host = validate_host(host)
        validated_port = validate_port(port)
        target_url = f"{scheme.lower()}://{validated_host}:{validated_port}{path}"
        return self.open(
            url=target_url,
            bind=bind,
            listen_port=listen_port,
            url_only=url_only,
            session=session,
            server=server,
            timeout=timeout,
            purpose=f"view:{view}",
        )

    def build_share_argv(
        self,
        *,
        url: str | None = None,
        host: str | None = None,
        port: int | None = None,
        bind: str = "127.0.0.1",
        listen_port: int = 0,
        session: str | None = None,
        server: str | None = None,
    ) -> list[str]:
        """Build a validated argv list for ``rex forward share``."""
        has_url = url is not None
        has_hp = host is not None or port is not None
        if has_url == has_hp:
            raise ValueError("Specify either url or host+port for forward share")
        validated_bind = validate_host(bind, allow_wildcard=True)
        validated_listen_port = validate_port(listen_port, allow_ephemeral=True)
        if url is not None:
            target = validate_forward_url(url)
        else:
            validated_host = validate_host(host if host is not None else "127.0.0.1")
            validated_port = validate_port(port)
            target = f"{validated_host}:{validated_port}"

        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "share"]
        if resolved_session is not None:
            argv.extend(["-s", resolved_session])
        argv.extend(["--bind", validated_bind, "--port", str(validated_listen_port), "--", target])
        return argv

    def share(
        self,
        *,
        url: str | None = None,
        host: str | None = None,
        port: int | None = None,
        bind: str = "127.0.0.1",
        listen_port: int = 0,
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
        purpose: str | None = None,
    ) -> ForwardReceipt:
        """Invoke ``rex forward share`` and record a receipt."""
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = self.build_share_argv(
            url=url,
            host=host,
            port=port,
            bind=bind,
            listen_port=listen_port,
            session=resolved_session,
            server=resolved_server,
        )
        result = self._run_cli("share", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(result.stderr, f"rex forward share exited {result.returncode}")
            receipt = self._record_receipt(
                subcommand="share",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                purpose=purpose,
                detail=detail,
            )
            raise RexRemoteError(
                "forward_share_failed", "forward.share", detail, receipt=receipt.to_dict()
            )
        shared_endpoint = next(
            (line.strip() for line in result.stdout.splitlines() if line.strip()), None
        )
        if shared_endpoint is not None and "://" in shared_endpoint:
            shared_endpoint = validate_forward_url(shared_endpoint)
        return self._record_receipt(
            subcommand="share",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
            forwarded_url=shared_endpoint,
            purpose=purpose,
        )

    def build_ssh_agent_argv(
        self,
        *,
        agent_socket: str | None = None,
        session: str | None = None,
        server: str | None = None,
    ) -> list[str]:
        """Build a validated argv list for ``rex forward ssh-agent``."""
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "ssh-agent"]
        if resolved_session is not None:
            argv.extend(["-s", resolved_session])
        if agent_socket is not None:
            argv.extend(["--agent", validate_unix_socket_path(agent_socket, allow_tilde=True)])
        return argv

    def ssh_agent(
        self,
        *,
        agent_socket: str | None = None,
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
    ) -> ForwardReceipt:
        """Forward the local SSH agent socket to a remote Rex session."""
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = self.build_ssh_agent_argv(
            agent_socket=agent_socket,
            session=resolved_session,
            server=resolved_server,
        )
        result = self._run_cli("ssh-agent", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(
                result.stderr, f"rex forward ssh-agent exited {result.returncode}"
            )
            receipt = self._record_receipt(
                subcommand="ssh-agent",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                detail=detail,
            )
            raise RexRemoteError(
                "forward_ssh_agent_failed",
                "forward.ssh-agent",
                detail,
                receipt=receipt.to_dict(),
            )
        return self._record_receipt(
            subcommand="ssh-agent",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
        )

    def list(
        self,
        *,
        session: str | None = None,
        all_sessions: bool = False,
        server: str | None = None,
        timeout: float | None = None,
    ) -> tuple[ForwardEntry, ...]:
        """List active/orphaned forwards via ``rex forward ls --json --short=false``."""
        if type(all_sessions) is not bool:
            raise ValueError("all_sessions must be a boolean")
        if all_sessions and session is not None:
            raise ValueError("Cannot specify both session and all_sessions=True")
        resolved_server = self._resolve_server(server)
        resolved_session = None if all_sessions else self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "ls", "--json", "--short=false"]
        if all_sessions:
            argv.append("--all")
        elif resolved_session is not None:
            argv.extend(["-s", resolved_session])
        result = self._run_cli("list", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(result.stderr, f"rex forward ls exited {result.returncode}")
            receipt = self._record_receipt(
                subcommand="list",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                detail=detail,
            )
            raise RexRemoteError(
                "forward_list_failed", "forward.list", detail, receipt=receipt.to_dict()
            )
        raw_out = result.stdout.strip()
        parsed: Any = []
        if raw_out:
            try:
                parsed = json.loads(raw_out)
            except ValueError as exc:
                raise RexRemoteError(
                    "invalid_forward_list",
                    "forward.list",
                    "rex forward ls returned invalid JSON.",
                ) from exc
        if isinstance(parsed, Mapping):
            rows = parsed.get("forwards", [])
        elif isinstance(parsed, list):
            rows = parsed
        else:
            raise RexRemoteError(
                "invalid_forward_list",
                "forward.list",
                "rex forward ls returned an unexpected JSON payload.",
            )
        entries: list[ForwardEntry] = []
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            fid = str(item.get("id") or item.get("forward_id") or item.get("block_id") or "")
            if not fid:
                continue
            entries.append(
                ForwardEntry(
                    forward_id=fid,
                    direction=str(item.get("direction") or ""),
                    listen=str(item.get("listen") or ""),
                    connect=str(item.get("connect") or ""),
                    state=str(item.get("state") or "unknown"),
                    session_id=(
                        str(item["session_id"])
                        if isinstance(item.get("session_id"), str)
                        else None
                    ),
                    raw=dict(item),
                )
            )
        self._record_receipt(
            subcommand="list",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
            detail=f"listed {len(entries)} forward(s)",
        )
        return tuple(entries)

    def close(
        self,
        *,
        forward_ids: Sequence[str] = (),
        orphaned: bool = False,
        close_all: bool = False,
        session: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
    ) -> ForwardReceipt:
        """Close specific forwards, orphaned forwards, or all forwards in a session."""
        if type(orphaned) is not bool or type(close_all) is not bool:
            raise ValueError("orphaned and close_all must be booleans")
        if isinstance(forward_ids, (str, bytes)):
            raise TypeError("forward_ids must be a sequence of forward ID strings")
        validated_ids = tuple(validate_forward_id(fid) for fid in forward_ids)
        modes = sum((bool(validated_ids), orphaned, close_all))
        if modes != 1:
            raise ValueError("Specify exactly one of forward_ids, orphaned=True, or close_all=True")
        resolved_server = self._resolve_server(server)
        resolved_session = self._resolve_session(session)
        argv = [*self._base_argv(resolved_server), "close"]
        if resolved_session is not None:
            argv.extend(["-s", resolved_session])
        if orphaned:
            argv.append("--orphaned")
        elif close_all:
            argv.append("--all")
        else:
            argv.append("--")
            argv.extend(validated_ids)
        result = self._run_cli("close", argv, timeout=self._resolve_timeout(timeout))
        if result.returncode != 0:
            detail = _last_error_line(result.stderr, f"rex forward close exited {result.returncode}")
            receipt = self._record_receipt(
                subcommand="close",
                argv=argv,
                server=resolved_server,
                session_id=resolved_session,
                ok=False,
                closed_ids=validated_ids,
                detail=detail,
            )
            raise RexRemoteError(
                "forward_close_failed", "forward.close", detail, receipt=receipt.to_dict()
            )
        return self._record_receipt(
            subcommand="close",
            argv=argv,
            server=resolved_server,
            session_id=resolved_session,
            ok=True,
            closed_ids=validated_ids,
        )


# ---------------------------------------------------------------- 3. Rex audio CLI (`rex microphone` / `rex speaker`)


def _last_error_line(stderr: str, fallback: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else fallback


@dataclass(frozen=True, slots=True)
class AudioPrivacyPolicy:
    """Privacy defaults for Rex audio CLI integration: mic off at rest, zero raw audio retained."""

    mic_off_at_rest: bool = True
    retain_raw_audio: bool = False
    require_explicit_access_request: bool = True

    def __post_init__(self) -> None:
        if self.mic_off_at_rest is not True:
            raise ValueError("Privacy invariant violation: microphone must remain off at rest")
        if self.retain_raw_audio is not False:
            raise ValueError("Privacy invariant violation: raw audio retention is strictly forbidden")
        if type(self.require_explicit_access_request) is not bool:
            raise ValueError("require_explicit_access_request must be a boolean")


@dataclass(frozen=True, slots=True)
class MicrophoneStatus:
    """Typed status for ``rex microphone status|access`` with zero raw audio retained."""

    permission: str
    active: bool
    muted: bool
    device: str | None = None
    raw_audio_retained: bool = False
    supported: bool = True
    diagnostic: str | None = None
    remediation: str | None = None

    def __post_init__(self) -> None:
        if self.raw_audio_retained is not False:
            raise ValueError("MicrophoneStatus must never retain raw audio")

    def to_dict(self) -> dict[str, Any]:
        return {
            "permission": self.permission,
            "active": self.active,
            "muted": self.muted,
            "device": self.device,
            "raw_audio_retained": False,
            "supported": self.supported,
            "diagnostic": self.diagnostic,
            "remediation": self.remediation,
        }


@dataclass(frozen=True, slots=True)
class SpeakerStatus:
    """Typed status for ``rex speaker`` operations."""

    available: bool
    muted: bool
    volume: int | None = None
    device: str | None = None
    supported: bool = True
    diagnostic: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "muted": self.muted,
            "volume": self.volume,
            "device": self.device,
            "supported": self.supported,
            "diagnostic": self.diagnostic,
        }


class RexAudioAdapter:
    """Typed adapter for ``rex microphone status|access`` and ``rex speaker`` with privacy defaults."""

    def __init__(
        self,
        *,
        rex_bin: str = "rex",
        default_server: str | None = None,
        policy: AudioPrivacyPolicy | None = None,
        runner: CommandRunner | None = None,
        receipt_log: RemoteReceiptLog | None = None,
        default_timeout: float = 10.0,
    ) -> None:
        if type(rex_bin) is not str or not rex_bin or _has_control_chars(rex_bin):
            raise ValueError("rex_bin must be a non-empty executable name or path")
        self._rex_bin = rex_bin
        self._default_server = (
            validate_server_target(default_server) if default_server is not None else None
        )
        self._policy = policy if policy is not None else AudioPrivacyPolicy()
        self._runner = runner if runner is not None else _default_command_runner
        self._receipt_log = receipt_log if receipt_log is not None else RemoteReceiptLog()
        self._default_timeout = float(default_timeout)
        if self._default_timeout <= 0:
            raise ValueError("default_timeout must be positive")

    @property
    def policy(self) -> AudioPrivacyPolicy:
        return self._policy

    def _base_argv(self, server: str | None) -> list[str]:
        resolved = self._default_server if server is None else validate_server_target(server)
        argv = [self._rex_bin, "--autostart=false"]
        if resolved is not None:
            argv.extend(["-S", resolved])
        return argv

    def _run_audio_json(
        self,
        stage: str,
        argv: Sequence[str],
        *,
        timeout: float | None,
    ) -> tuple[CommandResult, dict[str, Any] | None]:
        eff_timeout = self._default_timeout if timeout is None else float(timeout)
        if eff_timeout <= 0:
            raise ValueError("timeout must be positive")
        try:
            result = self._runner(tuple(argv), _environment(), eff_timeout)
        except subprocess.TimeoutExpired as exc:
            raise RexRemoteError(
                "audio_timeout",
                stage,
                f"Rex audio command ({stage}) timed out after {eff_timeout:g}s.",
            ) from exc
        except OSError as exc:
            raise RexRemoteError(
                "rex_unavailable",
                stage,
                f"Rex CLI unavailable for {stage}: {exc}",
            ) from exc
        raw = result.stdout.strip()
        parsed: dict[str, Any] | None = None
        if raw:
            try:
                loaded = json.loads(raw)
            except ValueError:
                loaded = None
            if isinstance(loaded, dict):
                # Strip any raw audio fields immediately; zero raw audio retained.
                parsed = {
                    k: v
                    for k, v in loaded.items()
                    if str(k).lower() not in _REDACTED_KEYS
                }
        return result, parsed

    @staticmethod
    def _normalize_permission(raw: object) -> str:
        if type(raw) is not str:
            return "unknown"
        lowered = raw.strip().lower().replace("-", "_").replace(" ", "_")
        if lowered in {"authorized", "allowed", "granted"}:
            return "granted"
        if lowered in {"denied", "refused", "rejected"}:
            return "denied"
        if lowered in _KNOWN_MIC_PERMISSIONS:
            return lowered
        return "unknown"

    @staticmethod
    def _is_unsupported_cli_error(stderr: str) -> bool:
        lower = stderr.lower()
        return (
            "unknown command" in lower
            or "unsupported" in lower
            or "not found" in lower
            or "usage:\n  rex [command]" in lower
        )

    @staticmethod
    def _is_permission_denied_error(stderr: str) -> bool:
        lower = stderr.lower()
        return (
            "permission denied" in lower
            or "access denied" in lower
            or "not authorized" in lower
            or "denied" in lower
            or "restricted" in lower
        )

    def _build_mic_status(self, data: Mapping[str, Any]) -> MicrophoneStatus:
        permission = self._normalize_permission(
            data.get("permission") or data.get("authorization") or data.get("status")
        )
        device = data.get("device") if type(data.get("device")) is str else None
        supported = bool(data.get("supported", True))
        # Privacy default: microphone is strictly off at rest; never treated as capturing.
        active_reported = bool(data.get("active", False))
        diagnostic: str | None = None
        remediation: str | None = None
        if not supported or permission == "unavailable":
            diagnostic = "Microphone hardware or Rex audio CLI is unavailable on this host."
            remediation = "Continue with text input or verify a local audio input device is connected."
        elif permission in {"denied", "restricted"}:
            diagnostic = (
                "Microphone access is denied by system privacy settings; "
                "microphone remains off and zero audio is captured."
            )
            remediation = (
                "Grant microphone access to Rex in System Settings > Privacy & Security > Microphone, "
                "or continue with text input."
            )
        elif permission == "not_determined":
            diagnostic = (
                "Microphone permission has not been granted yet; microphone remains off at rest."
            )
            remediation = (
                "Run an explicit microphone access request when you want voice input, "
                "or continue with text input."
            )
        elif active_reported and self._policy.mic_off_at_rest:
            diagnostic = (
                "Rex reported an active microphone stream while Synth Code requires microphone off at rest; "
                "no raw audio is captured or retained."
            )
            remediation = "Stop external microphone capture when voice input is not in use."
        # Enforce mic strictly off at rest in the adapter's state when permission is not granted.
        effective_active = False if (self._policy.mic_off_at_rest or permission != "granted") else active_reported
        muted = bool(data.get("muted", not effective_active))
        if permission != "granted":
            muted = True
        return MicrophoneStatus(
            permission=permission,
            active=effective_active,
            muted=muted,
            device=device,
            raw_audio_retained=False,
            supported=supported,
            diagnostic=diagnostic,
            remediation=remediation,
        )

    def microphone_status(
        self,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> MicrophoneStatus:
        """Query ``rex microphone status --json`` without activating capture or retaining audio."""
        argv = [*self._base_argv(server), "microphone", "status", "--json"]
        result, parsed = self._run_audio_json("microphone.status", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_permission_denied_error(result.stderr):
                status = self._build_mic_status({"permission": "denied", "active": False, "muted": True})
                self._receipt_log.record(
                    AUDIO_RECEIPT_SCHEMA,
                    "microphone.status",
                    {**status.to_dict(), "ok": True},
                )
                return status
            if self._is_unsupported_cli_error(result.stderr):
                status = MicrophoneStatus(
                    permission="unavailable",
                    active=False,
                    muted=True,
                    raw_audio_retained=False,
                    supported=False,
                    diagnostic="Rex microphone CLI subcommand is not supported by this Rex binary.",
                    remediation="Upgrade Rex to an audio-enabled API 37+ build or use text input.",
                )
                self._receipt_log.record(
                    AUDIO_RECEIPT_SCHEMA,
                    "microphone.status",
                    {**status.to_dict(), "ok": False},
                )
                return status
            detail = _last_error_line(result.stderr, f"rex microphone status exited {result.returncode}")
            raise RexRemoteError("microphone_status_failed", "microphone.status", detail)
        if parsed is None:
            raise RexRemoteError(
                "invalid_audio_response",
                "microphone.status",
                "rex microphone status returned non-JSON output.",
            )
        status = self._build_mic_status(parsed)
        self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "microphone.status",
            {**status.to_dict(), "ok": True},
        )
        return status

    def microphone_access(
        self,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> MicrophoneStatus:
        """Request/verify microphone access via ``rex microphone access --json`` (fail-closed on denial)."""
        argv = [*self._base_argv(server), "microphone", "access", "--json"]
        result, parsed = self._run_audio_json("microphone.access", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_permission_denied_error(result.stderr):
                denied = self._build_mic_status({"permission": "denied", "active": False, "muted": True})
                receipt = self._receipt_log.record(
                    AUDIO_RECEIPT_SCHEMA,
                    "microphone.access",
                    {**denied.to_dict(), "ok": False, "code": "microphone_permission_denied"},
                )
                raise RexRemoteError(
                    "microphone_permission_denied",
                    "microphone.access",
                    denied.diagnostic or "Microphone access denied by system privacy policy.",
                    receipt=receipt,
                    diagnostics=denied.to_dict(),
                )
            if self._is_unsupported_cli_error(result.stderr):
                raise RexRemoteError(
                    "audio_cli_unsupported",
                    "microphone.access",
                    "Rex microphone access CLI subcommand is not supported by this Rex binary.",
                )
            detail = _last_error_line(result.stderr, f"rex microphone access exited {result.returncode}")
            raise RexRemoteError("microphone_access_failed", "microphone.access", detail)
        if parsed is None:
            raise RexRemoteError(
                "invalid_audio_response",
                "microphone.access",
                "rex microphone access returned non-JSON output.",
            )
        status = self._build_mic_status(parsed)
        if status.permission in {"denied", "restricted"}:
            receipt = self._receipt_log.record(
                AUDIO_RECEIPT_SCHEMA,
                "microphone.access",
                {**status.to_dict(), "ok": False, "code": "microphone_permission_denied"},
            )
            raise RexRemoteError(
                "microphone_permission_denied",
                "microphone.access",
                status.diagnostic or "Microphone access denied by system privacy policy.",
                receipt=receipt,
                diagnostics=status.to_dict(),
            )
        self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "microphone.access",
            {**status.to_dict(), "ok": status.permission == "granted"},
        )
        return status

    @staticmethod
    def _build_speaker_status(data: Mapping[str, Any]) -> SpeakerStatus:
        vol_raw = data.get("volume")
        volume: int | None = None
        if type(vol_raw) is int and 0 <= vol_raw <= 100:
            volume = vol_raw
        elif type(vol_raw) is float and 0.0 <= vol_raw <= 1.0:
            volume = round(vol_raw * 100)
        device = data.get("device") if type(data.get("device")) is str else None
        supported = bool(data.get("supported", True))
        available = bool(data.get("available", supported))
        muted = bool(data.get("muted", False))
        diagnostic = data.get("diagnostic") if type(data.get("diagnostic")) is str else None
        return SpeakerStatus(
            available=available,
            muted=muted,
            volume=volume,
            device=device,
            supported=supported,
            diagnostic=diagnostic,
        )

    def speaker_status(
        self,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> SpeakerStatus:
        """Query ``rex speaker status --json``."""
        argv = [*self._base_argv(server), "speaker", "status", "--json"]
        result, parsed = self._run_audio_json("speaker.status", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_unsupported_cli_error(result.stderr):
                status = SpeakerStatus(
                    available=False,
                    muted=True,
                    supported=False,
                    diagnostic="Rex speaker CLI subcommand is not supported by this Rex binary.",
                )
                self._receipt_log.record(
                    AUDIO_RECEIPT_SCHEMA,
                    "speaker.status",
                    {**status.to_dict(), "ok": False},
                )
                return status
            detail = _last_error_line(result.stderr, f"rex speaker status exited {result.returncode}")
            raise RexRemoteError("speaker_status_failed", "speaker.status", detail)
        if parsed is None:
            raise RexRemoteError(
                "invalid_audio_response",
                "speaker.status",
                "rex speaker status returned non-JSON output.",
            )
        status = self._build_speaker_status(parsed)
        self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "speaker.status",
            {**status.to_dict(), "ok": True},
        )
        return status

    def speaker_mute(
        self,
        *,
        muted: bool,
        server: str | None = None,
        timeout: float | None = None,
    ) -> SpeakerStatus:
        """Set Rex speaker mute state via ``rex speaker mute --on|--off --json``."""
        if type(muted) is not bool:
            raise ValueError("muted must be a boolean")
        argv = [
            *self._base_argv(server),
            "speaker",
            "mute",
            "--on" if muted else "--off",
            "--json",
        ]
        result, parsed = self._run_audio_json("speaker.mute", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_unsupported_cli_error(result.stderr):
                raise RexRemoteError(
                    "audio_cli_unsupported",
                    "speaker.mute",
                    "Rex speaker mute CLI subcommand is not supported by this Rex binary.",
                )
            detail = _last_error_line(result.stderr, f"rex speaker mute exited {result.returncode}")
            raise RexRemoteError("speaker_mute_failed", "speaker.mute", detail)
        data = parsed if parsed is not None else {"available": True, "muted": muted}
        status = self._build_speaker_status({"muted": muted, **data})
        self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "speaker.mute",
            {**status.to_dict(), "ok": True},
        )
        return status

    def speaker_volume(
        self,
        level: int,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> SpeakerStatus:
        """Set Rex speaker output volume (integer percentage 0..100)."""
        if type(level) is not int or not 0 <= level <= 100:
            raise ValueError("level must be an integer between 0 and 100")
        argv = [*self._base_argv(server), "speaker", "volume", str(level), "--json"]
        result, parsed = self._run_audio_json("speaker.volume", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_unsupported_cli_error(result.stderr):
                raise RexRemoteError(
                    "audio_cli_unsupported",
                    "speaker.volume",
                    "Rex speaker volume CLI subcommand is not supported by this Rex binary.",
                )
            detail = _last_error_line(result.stderr, f"rex speaker volume exited {result.returncode}")
            raise RexRemoteError("speaker_volume_failed", "speaker.volume", detail)
        data = parsed if parsed is not None else {"available": True, "muted": False, "volume": level}
        status = self._build_speaker_status({"volume": level, **data})
        self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "speaker.volume",
            {**status.to_dict(), "ok": True},
        )
        return status

    def speaker_play_cue(
        self,
        cue: str,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Play a validated built-in audio cue via ``rex speaker play --cue <cue> --json``."""
        validated_cue = validate_audio_cue(cue)
        argv = [*self._base_argv(server), "speaker", "play", "--cue", validated_cue, "--json"]
        result, parsed = self._run_audio_json("speaker.play", argv, timeout=timeout)
        if result.returncode != 0:
            if self._is_unsupported_cli_error(result.stderr):
                raise RexRemoteError(
                    "audio_cli_unsupported",
                    "speaker.play",
                    "Rex speaker play CLI subcommand is not supported by this Rex binary.",
                )
            detail = _last_error_line(result.stderr, f"rex speaker play exited {result.returncode}")
            raise RexRemoteError("speaker_play_failed", "speaker.play", detail)
        receipt = self._receipt_log.record(
            AUDIO_RECEIPT_SCHEMA,
            "speaker.play",
            {
                "cue": validated_cue,
                "played": bool((parsed or {}).get("played", True)),
                "ok": True,
            },
        )
        return {
            "cue": validated_cue,
            "played": bool((parsed or {}).get("played", True)),
            "receipt": receipt,
        }


# ---------------------------------------------------------------- 4. Block-plugin hot restart (`server.plugin_restart`)


@dataclass(frozen=True, slots=True)
class PluginHealthCheck:
    """One bounded post-restart health-check observation."""

    attempt: int
    healthy: bool
    detail: str
    observed: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "healthy": self.healthy,
            "detail": self.detail,
            "observed": dict(self.observed),
        }


@dataclass(frozen=True, slots=True)
class PluginRestartDiagnostics:
    """Structured error and rollback diagnostics for ``server.plugin_restart``."""

    plugin: str
    stage: str
    code: str
    detail: str
    pre_state: dict[str, Any] | None = None
    post_state: dict[str, Any] | None = None
    health_checks: tuple[PluginHealthCheck, ...] = ()
    rollback_attempted: bool = False
    rollback_succeeded: bool | None = None
    rollback_error: str | None = None
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin": self.plugin,
            "stage": self.stage,
            "code": self.code,
            "detail": self.detail,
            "pre_state": dict(self.pre_state) if self.pre_state is not None else None,
            "post_state": dict(self.post_state) if self.post_state is not None else None,
            "health_checks": [check.to_dict() for check in self.health_checks],
            "rollback_attempted": self.rollback_attempted,
            "rollback_succeeded": self.rollback_succeeded,
            "rollback_error": self.rollback_error,
            "remediation": self.remediation,
        }


@dataclass(frozen=True, slots=True)
class PluginRestartResult:
    """Typed result for a verified ``server.plugin_restart`` operation."""

    plugin: str
    restarted: bool
    healthy: bool
    rolled_back: bool
    reply: dict[str, Any]
    pre_state: dict[str, Any] | None = None
    post_state: dict[str, Any] | None = None
    health_checks: tuple[PluginHealthCheck, ...] = ()
    receipt: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plugin": self.plugin,
            "restarted": self.restarted,
            "healthy": self.healthy,
            "rolled_back": self.rolled_back,
            "reply": dict(self.reply),
            "pre_state": dict(self.pre_state) if self.pre_state is not None else None,
            "post_state": dict(self.post_state) if self.post_state is not None else None,
            "health_checks": [check.to_dict() for check in self.health_checks],
            "receipt": dict(self.receipt),
        }


HealthCheckFn = Callable[[str, Mapping[str, Any]], tuple[bool, Mapping[str, Any] | str]]
RollbackFn = Callable[[str, Mapping[str, Any] | None], Any]


class RexPluginRestartClient:
    """Typed client wrapper for ``server.plugin_restart`` with health checks and rollback diagnostics."""

    def __init__(
        self,
        *,
        server: str | None = None,
        caller: RexApiCaller | None = None,
        timeout: float | None = None,
        receipt_log: RemoteReceiptLog | None = None,
    ) -> None:
        self._server = validate_server_target(server) if server is not None else None
        self._caller = caller
        self._timeout = timeout
        self._receipt_log = receipt_log if receipt_log is not None else RemoteReceiptLog()

    def _call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        server: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        target_server = self._server if server is None else validate_server_target(server)
        eff_timeout = self._timeout if timeout is None else timeout
        if self._caller is not None:
            reply = self._caller(method, dict(params) if params is not None else None)
            if not isinstance(reply, Mapping):
                raise RexClientError(
                    "invalid_response",
                    method,
                    f"Rex API caller returned non-mapping for {method}",
                    method=method,
                )
            return dict(reply)
        return call_rex_api(
            method,
            params,
            server=target_server,
            timeout=eff_timeout,
        )

    def _capture_status(self, *, server: str | None, timeout: float | None) -> dict[str, Any] | None:
        try:
            return self._call("server.status", None, server=server, timeout=timeout)
        except RexClientError:
            return None

    def _default_health_check(
        self,
        plugin: str,
        *,
        server: str | None,
        timeout: float | None,
    ) -> tuple[bool, dict[str, Any], str]:
        try:
            status = self._call("server.status", None, server=server, timeout=timeout)
        except RexClientError as exc:
            return False, {"error": exc.payload()}, f"server.status probe failed: {exc}"
        plugins = status.get("plugins")
        if isinstance(plugins, Mapping) and plugin in plugins:
            entry = plugins[plugin]
            if isinstance(entry, Mapping):
                state = str(entry.get("state") or entry.get("status") or "").lower()
                healthy = bool(entry.get("healthy", state in {"", "ok", "ready", "running", "healthy"}))
                if state in {"failed", "error", "crashed", "stopped", "unhealthy"}:
                    healthy = False
                return (
                    healthy,
                    {"server_status": status, "plugin_entry": dict(entry)},
                    f"plugin {plugin} reported state={state or ('healthy' if healthy else 'unhealthy')}",
                )
        if isinstance(plugins, list):
            for entry in plugins:
                if isinstance(entry, Mapping) and (
                    entry.get("name") == plugin or entry.get("id") == plugin
                ):
                    state = str(entry.get("state") or entry.get("status") or "").lower()
                    healthy = bool(
                        entry.get("healthy", state in {"", "ok", "ready", "running", "healthy"})
                    )
                    if state in {"failed", "error", "crashed", "stopped", "unhealthy"}:
                        healthy = False
                    return (
                        healthy,
                        {"server_status": status, "plugin_entry": dict(entry)},
                        f"plugin {plugin} reported state={state or ('healthy' if healthy else 'unhealthy')}",
                    )
        # If server.status is healthy and doesn't enumerate plugins, verify server is not marked unhealthy.
        if status.get("healthy") is False or str(status.get("status", "")).lower() in {
            "unhealthy",
            "error",
            "degraded",
        }:
            return False, {"server_status": status}, "Rex server reported unhealthy status after restart"
        return True, {"server_status": status}, f"server.status healthy after restarting {plugin}"

    def _attempt_rollback(
        self,
        plugin: str,
        pre_state: dict[str, Any] | None,
        rollback: RollbackFn | None,
        auto_rollback: bool,
    ) -> tuple[bool, bool | None, str | None]:
        if not auto_rollback or rollback is None:
            return False, None, None
        try:
            rollback(plugin, pre_state)
        except Exception as exc:  # noqa: BLE001 - preserve rollback failure in diagnostics
            return True, False, str(exc)
        return True, True, None

    def restart(
        self,
        plugin: str,
        *,
        reason: str | None = None,
        server: str | None = None,
        timeout: float | None = None,
        health_check: HealthCheckFn | None = None,
        health_check_attempts: int = 3,
        health_check_interval_seconds: float = 0.0,
        rollback: RollbackFn | None = None,
        auto_rollback: bool = True,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> PluginRestartResult:
        """Hot-restart a Rex block plugin via ``server.plugin_restart`` with verified health checks."""
        validated_plugin = validate_plugin_name(plugin)
        if reason is not None and (
            type(reason) is not str
            or not reason.strip()
            or len(reason) > 256
            or _has_control_chars(reason)
        ):
            raise ValueError("reason must be a non-empty string (<= 256 chars) without control chars")
        if type(health_check_attempts) is not int or not 1 <= health_check_attempts <= 20:
            raise ValueError("health_check_attempts must be an integer between 1 and 20")
        if (
            type(health_check_interval_seconds) not in (int, float)
            or float(health_check_interval_seconds) < 0.0
            or float(health_check_interval_seconds) > 30.0
        ):
            raise ValueError("health_check_interval_seconds must be between 0 and 30")
        if type(auto_rollback) is not bool:
            raise ValueError("auto_rollback must be a boolean")

        pre_state = self._capture_status(server=server, timeout=timeout)
        params: dict[str, Any] = {"plugin": validated_plugin}
        if reason is not None:
            params["reason"] = reason.strip()

        try:
            reply = self._call(
                "server.plugin_restart",
                params,
                server=server,
                timeout=timeout,
            )
        except RexClientError as exc:
            rb_attempted, rb_ok, rb_err = self._attempt_rollback(
                validated_plugin, pre_state, rollback, auto_rollback
            )
            code = (
                "plugin_restart_unsupported"
                if exc.code in {"method_not_found", "not_found", "unsupported"}
                else "plugin_restart_failed"
            )
            remediation = (
                "Ensure the target Rex server supports API 37+ server.plugin_restart."
                if code == "plugin_restart_unsupported"
                else "Inspect plugin server logs and restore the previous plugin build if needed."
            )
            diagnostics = PluginRestartDiagnostics(
                plugin=validated_plugin,
                stage="restart",
                code=code,
                detail=str(exc),
                pre_state=pre_state,
                rollback_attempted=rb_attempted,
                rollback_succeeded=rb_ok,
                rollback_error=rb_err,
                remediation=remediation,
            )
            receipt = self._receipt_log.record(
                PLUGIN_RESTART_RECEIPT_SCHEMA,
                "plugin_restart.failed",
                {
                    "plugin": validated_plugin,
                    "ok": False,
                    "code": code,
                    "rollback_attempted": rb_attempted,
                    "rollback_succeeded": rb_ok,
                },
            )
            raise RexRemoteError(
                code,
                "server.plugin_restart",
                f"Block plugin restart failed for {validated_plugin}: {exc}",
                status=exc.status,
                receipt=receipt,
                diagnostics=diagnostics.to_dict(),
            ) from exc

        checks: list[PluginHealthCheck] = []
        post_state: dict[str, Any] | None = None
        sleeper = sleep_fn if sleep_fn is not None else time.sleep
        healthy = False
        for attempt in range(1, health_check_attempts + 1):
            if health_check is not None:
                try:
                    ok, info = health_check(validated_plugin, reply)
                    if isinstance(info, Mapping):
                        observed = dict(info)
                        detail = str(observed.get("detail") or ("healthy" if ok else "unhealthy"))
                    else:
                        observed = {}
                        detail = str(info)
                except Exception as exc:  # noqa: BLE001 - capture custom probe failure cleanly
                    ok = False
                    observed = {"exception": type(exc).__name__}
                    detail = f"health check raised {type(exc).__name__}: {exc}"
            else:
                ok, observed, detail = self._default_health_check(
                    validated_plugin, server=server, timeout=timeout
                )
            post_state = observed if observed else post_state
            checks.append(
                PluginHealthCheck(
                    attempt=attempt,
                    healthy=bool(ok),
                    detail=detail,
                    observed=observed,
                )
            )
            if ok:
                healthy = True
                break
            if attempt < health_check_attempts and health_check_interval_seconds > 0:
                sleeper(float(health_check_interval_seconds))

        if not healthy:
            rb_attempted, rb_ok, rb_err = self._attempt_rollback(
                validated_plugin, pre_state, rollback, auto_rollback
            )
            last_detail = checks[-1].detail if checks else "Plugin failed post-restart health check"
            diagnostics = PluginRestartDiagnostics(
                plugin=validated_plugin,
                stage="health_check",
                code="plugin_health_check_failed",
                detail=last_detail,
                pre_state=pre_state,
                post_state=post_state,
                health_checks=tuple(checks),
                rollback_attempted=rb_attempted,
                rollback_succeeded=rb_ok,
                rollback_error=rb_err,
                remediation=(
                    "Rollback succeeded; inspect failed plugin build before retrying restart."
                    if rb_ok is True
                    else "Plugin failed post-restart health verification; roll back the plugin binary and inspect Rex server logs."
                ),
            )
            receipt = self._receipt_log.record(
                PLUGIN_RESTART_RECEIPT_SCHEMA,
                "plugin_restart.unhealthy",
                {
                    "plugin": validated_plugin,
                    "ok": False,
                    "code": "plugin_health_check_failed",
                    "attempts": len(checks),
                    "rollback_attempted": rb_attempted,
                    "rollback_succeeded": rb_ok,
                },
            )
            raise RexRemoteError(
                "plugin_health_check_failed",
                "server.plugin_restart",
                f"Block plugin {validated_plugin} failed health verification after {len(checks)} attempt(s): {last_detail}",
                receipt=receipt,
                diagnostics=diagnostics.to_dict(),
            )

        receipt = self._receipt_log.record(
            PLUGIN_RESTART_RECEIPT_SCHEMA,
            "plugin_restart.ok",
            {
                "plugin": validated_plugin,
                "ok": True,
                "attempts": len(checks),
                "restarted": True,
                "healthy": True,
            },
        )
        return PluginRestartResult(
            plugin=validated_plugin,
            restarted=True,
            healthy=True,
            rolled_back=False,
            reply=reply,
            pre_state=pre_state,
            post_state=post_state,
            health_checks=tuple(checks),
            receipt=receipt,
        )


def restart_block_plugin(
    plugin: str,
    *,
    reason: str | None = None,
    server: str | None = None,
    caller: RexApiCaller | None = None,
    timeout: float | None = None,
    health_check: HealthCheckFn | None = None,
    health_check_attempts: int = 3,
    health_check_interval_seconds: float = 0.0,
    rollback: RollbackFn | None = None,
    auto_rollback: bool = True,
    receipt_log: RemoteReceiptLog | None = None,
) -> PluginRestartResult:
    """Convenience wrapper to hot-restart a Rex block plugin via ``server.plugin_restart``."""
    client = RexPluginRestartClient(
        server=server,
        caller=caller,
        timeout=timeout,
        receipt_log=receipt_log,
    )
    return client.restart(
        plugin,
        reason=reason,
        server=server,
        timeout=timeout,
        health_check=health_check,
        health_check_attempts=health_check_attempts,
        health_check_interval_seconds=health_check_interval_seconds,
        rollback=rollback,
        auto_rollback=auto_rollback,
    )
