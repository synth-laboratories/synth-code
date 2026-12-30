"""Built-in, reversible bandwidth and process QoS governor for Synth Code.

Applies user-space OS QoS (macOS ``taskpolicy -b/-B`` for LEDBAT + Wi-Fi WMM ``AC_BK``,
POSIX ``os.setpriority`` fallback on Linux) to the Synth Code runtime and its descendant
``synth_code.provider`` workers without ``sudo``, and persists active profile hints
atomically in ``<state_dir>/throttle.json``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Final, TypeAlias

__all__ = (
    "DEFAULT_TIMEOUT_SECONDS",
    "PROFILE_SPECS",
    "SCHEMA_VERSION",
    "STATE_FILENAME",
    "TASKPOLICY_BIN",
    "USAGE",
    "CommandRunner",
    "PidQosOutcome",
    "PidQosStatus",
    "ProfileSpec",
    "QosResult",
    "ThrottleAction",
    "ThrottleCommandResult",
    "ThrottleProfile",
    "ThrottleRefused",
    "ThrottleState",
    "ThrottleStateError",
    "apply_process_qos",
    "discover_synth_pids",
    "handle_throttle_command",
    "load_state",
    "parse_throttle_args",
    "profile_spec",
    "save_state",
    "state_path",
    "status",
)

SCHEMA_VERSION: Final[int] = 1
STATE_FILENAME: Final[str] = "throttle.json"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 5.0
TASKPOLICY_BIN: Final[str] = "/usr/sbin/taskpolicy"
USAGE: Final[str] = "Usage: /throttle [status|on|low|bg|conserve|strict|off|normal|help]"

_PS_COMMAND: Final[tuple[str, ...]] = ("ps", "-eo", "pid,ppid,command")
_POSIX_BACKGROUND_NICE: Final[int] = 10
_POSIX_NORMAL_NICE: Final[int] = 0
_STATE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "profile",
        "governed_pids",
        "max_concurrent_hint",
        "inter_turn_pacing_ms",
        "updated_at",
        "mechanism",
    }
)
_RUNTIME_BINARIES: Final[frozenset[str]] = frozenset({"synth-code-runtime", "synth-code-daemon"})
_PROVIDER_MODULE: Final[str] = "synth_code.provider"

CommandRunner: TypeAlias = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]
SetPriorityFn: TypeAlias = Callable[[int, int, int], None]


class ThrottleRefused(ValueError):
    """Raised when a throttle command or argument is invalid."""


class ThrottleStateError(RuntimeError):
    """Raised when persisted throttle state or process discovery fails."""


class ThrottleProfile(StrEnum):
    """Named bandwidth and scheduling profiles for Synth Code."""

    NORMAL = "normal"
    BACKGROUND = "background"
    CONSERVE = "conserve"


class ThrottleAction(StrEnum):
    """Parsed `/throttle` command action."""

    STATUS = "status"
    SET = "set"
    HELP = "help"


class PidQosStatus(StrEnum):
    """Per-PID outcome of applying OS QoS."""

    APPLIED = "applied"
    EXITED = "exited"
    PERMISSION_DENIED = "permission_denied"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class ProfileSpec:
    """Authoritative runtime parameters for one throttle profile."""

    profile: ThrottleProfile
    background_qos: bool
    max_concurrent_hint: int | None
    inter_turn_pacing_ms: int
    label: str

    def __post_init__(self) -> None:
        if self.max_concurrent_hint is not None and (
            type(self.max_concurrent_hint) is not int or self.max_concurrent_hint < 1
        ):
            raise ValueError("max_concurrent_hint must be None or a positive integer")
        if type(self.inter_turn_pacing_ms) is not int or self.inter_turn_pacing_ms < 0:
            raise ValueError("inter_turn_pacing_ms must be a non-negative integer")
        if not self.label:
            raise ValueError("label must be non-empty")


PROFILE_SPECS: Final[Mapping[ThrottleProfile, ProfileSpec]] = {
    ThrottleProfile.NORMAL: ProfileSpec(
        profile=ThrottleProfile.NORMAL,
        background_qos=False,
        max_concurrent_hint=None,
        inter_turn_pacing_ms=0,
        label="Normal",
    ),
    ThrottleProfile.BACKGROUND: ProfileSpec(
        profile=ThrottleProfile.BACKGROUND,
        background_qos=True,
        max_concurrent_hint=2,
        inter_turn_pacing_ms=0,
        label="Background",
    ),
    ThrottleProfile.CONSERVE: ProfileSpec(
        profile=ThrottleProfile.CONSERVE,
        background_qos=True,
        max_concurrent_hint=1,
        inter_turn_pacing_ms=750,
        label="Conserve",
    ),
}

_COMMAND_ALIASES: Final[Mapping[str, tuple[ThrottleAction, ThrottleProfile | None]]] = {
    "": (ThrottleAction.STATUS, None),
    "status": (ThrottleAction.STATUS, None),
    "on": (ThrottleAction.SET, ThrottleProfile.BACKGROUND),
    "low": (ThrottleAction.SET, ThrottleProfile.BACKGROUND),
    "bg": (ThrottleAction.SET, ThrottleProfile.BACKGROUND),
    "background": (ThrottleAction.SET, ThrottleProfile.BACKGROUND),
    "conserve": (ThrottleAction.SET, ThrottleProfile.CONSERVE),
    "strict": (ThrottleAction.SET, ThrottleProfile.CONSERVE),
    "off": (ThrottleAction.SET, ThrottleProfile.NORMAL),
    "normal": (ThrottleAction.SET, ThrottleProfile.NORMAL),
    "help": (ThrottleAction.HELP, None),
    "-h": (ThrottleAction.HELP, None),
    "--help": (ThrottleAction.HELP, None),
}


def profile_spec(profile: ThrottleProfile) -> ProfileSpec:
    """Return the canonical ``ProfileSpec`` for ``profile``."""
    return PROFILE_SPECS[profile]


@dataclass(frozen=True, slots=True)
class PidQosOutcome:
    """Outcome of updating OS QoS for a single process."""

    pid: int
    status: PidQosStatus
    detail: str = ""

    def __post_init__(self) -> None:
        if type(self.pid) is not int or self.pid <= 0:
            raise ValueError(f"pid must be a positive integer, got {self.pid!r}")


@dataclass(frozen=True, slots=True)
class QosResult:
    """Aggregate result of ``apply_process_qos`` across target PIDs."""

    background: bool
    mechanism: str
    outcomes: tuple[PidQosOutcome, ...]

    @property
    def applied_pids(self) -> tuple[int, ...]:
        return tuple(o.pid for o in self.outcomes if o.status is PidQosStatus.APPLIED)

    @property
    def exited_pids(self) -> tuple[int, ...]:
        return tuple(o.pid for o in self.outcomes if o.status is PidQosStatus.EXITED)

    @property
    def unsupported_pids(self) -> tuple[int, ...]:
        return tuple(o.pid for o in self.outcomes if o.status is PidQosStatus.UNSUPPORTED)

    @property
    def failed_pids(self) -> tuple[int, ...]:
        return tuple(
            o.pid
            for o in self.outcomes
            if o.status in (PidQosStatus.FAILED, PidQosStatus.PERMISSION_DENIED)
        )

    @property
    def ok(self) -> bool:
        return not self.failed_pids

    @property
    def degraded(self) -> bool:
        return bool(self.failed_pids or self.unsupported_pids)


@dataclass(frozen=True, slots=True)
class ThrottleState:
    """Persisted governor state stored atomically in ``throttle.json``."""

    schema_version: int
    profile: ThrottleProfile
    governed_pids: tuple[int, ...]
    max_concurrent_hint: int | None
    inter_turn_pacing_ms: int
    updated_at: str
    mechanism: str | None = None

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ThrottleStateError(f"unsupported throttle schema_version: {self.schema_version!r}")
        if any(type(pid) is not int or pid <= 0 for pid in self.governed_pids):
            raise ThrottleStateError("governed_pids must contain only positive integers")
        if self.max_concurrent_hint is not None and (
            type(self.max_concurrent_hint) is not int or self.max_concurrent_hint < 1
        ):
            raise ThrottleStateError("max_concurrent_hint must be None or a positive integer")
        if type(self.inter_turn_pacing_ms) is not int or self.inter_turn_pacing_ms < 0:
            raise ThrottleStateError("inter_turn_pacing_ms must be a non-negative integer")
        if not self.updated_at:
            raise ThrottleStateError("updated_at must be non-empty")

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "profile": self.profile.value,
            "governed_pids": list(self.governed_pids),
            "max_concurrent_hint": self.max_concurrent_hint,
            "inter_turn_pacing_ms": self.inter_turn_pacing_ms,
            "updated_at": self.updated_at,
            "mechanism": self.mechanism,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, object]) -> ThrottleState:
        unknown = set(payload) - _STATE_KEYS
        if unknown:
            raise ThrottleStateError(f"unknown throttle state fields: {', '.join(sorted(unknown))}")
        missing = (_STATE_KEYS - {"mechanism"}) - set(payload)
        if missing:
            raise ThrottleStateError(f"missing throttle state fields: {', '.join(sorted(missing))}")

        raw_version = payload["schema_version"]
        if type(raw_version) is not int:
            raise ThrottleStateError("schema_version must be an integer")

        raw_profile = payload["profile"]
        if not isinstance(raw_profile, str):
            raise ThrottleStateError("profile must be a string")
        try:
            profile = ThrottleProfile(raw_profile)
        except ValueError as exc:
            raise ThrottleStateError(f"unknown throttle profile: {raw_profile!r}") from exc

        raw_pids = payload["governed_pids"]
        if not isinstance(raw_pids, list) or any(type(p) is not int or p <= 0 for p in raw_pids):
            raise ThrottleStateError("governed_pids must be a list of positive integers")

        raw_hint = payload["max_concurrent_hint"]
        if raw_hint is not None and (type(raw_hint) is not int or raw_hint < 1):
            raise ThrottleStateError("max_concurrent_hint must be null or a positive integer")

        raw_pacing = payload["inter_turn_pacing_ms"]
        if type(raw_pacing) is not int or raw_pacing < 0:
            raise ThrottleStateError("inter_turn_pacing_ms must be a non-negative integer")

        raw_updated = payload["updated_at"]
        if not isinstance(raw_updated, str) or not raw_updated:
            raise ThrottleStateError("updated_at must be a non-empty string")

        raw_mechanism = payload.get("mechanism")
        if raw_mechanism is not None and not isinstance(raw_mechanism, str):
            raise ThrottleStateError("mechanism must be null or a string")

        return cls(
            schema_version=raw_version,
            profile=profile,
            governed_pids=tuple(raw_pids),
            max_concurrent_hint=raw_hint,
            inter_turn_pacing_ms=raw_pacing,
            updated_at=raw_updated,
            mechanism=raw_mechanism,
        )


@dataclass(frozen=True, slots=True)
class ThrottleCommandResult:
    """Structured result returned by ``handle_throttle_command`` and ``status``."""

    action: ThrottleAction
    profile: ThrottleProfile
    status: str
    governed_pids: tuple[int, ...]
    max_concurrent_hint: int | None
    inter_turn_pacing_ms: int
    qos: QosResult | None = None
    state_path: Path | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": True if self.qos is None else self.qos.ok,
            "action": self.action.value,
            "profile": self.profile.value,
            "status": self.status,
            "governed_pids": list(self.governed_pids),
            "max_concurrent_hint": self.max_concurrent_hint,
            "inter_turn_pacing_ms": self.inter_turn_pacing_ms,
        }
        if self.qos is not None:
            payload["qos_mechanism"] = self.qos.mechanism
            payload["applied_pids"] = list(self.qos.applied_pids)
            payload["exited_pids"] = list(self.qos.exited_pids)
            payload["failed_pids"] = list(self.qos.failed_pids)
            if self.qos.unsupported_pids:
                payload["unsupported_pids"] = list(self.qos.unsupported_pids)
        return payload


def _default_runner(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run an argv list with no shell and process-group SIGKILL on timeout."""
    if not argv:
        raise ValueError("argv must be non-empty")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    cmd = list(argv)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(args=cmd, returncode=proc.returncode, stdout=stdout, stderr=stderr)


def _validate_positive_pid(pid: int) -> int:
    if type(pid) is not int or pid <= 0:
        raise ThrottleRefused(f"PID must be a positive integer, got {pid!r}")
    return pid


def _is_python_executable(token: str) -> bool:
    base = os.path.basename(token).lstrip("-").lower()
    return base.startswith(("python", "pypy"))


def _is_synth_process(command: str) -> bool:
    """Return True only for Synth Code runtime or provider worker processes."""
    tokens = command.split()
    if not tokens:
        return False
    exe_base = os.path.basename(tokens[0]).lstrip("-")
    if exe_base in _RUNTIME_BINARIES:
        return True
    if _is_python_executable(tokens[0]):
        for idx, tok in enumerate(tokens[1:], start=1):
            if tok == "-m" and idx + 1 < len(tokens) and tokens[idx + 1] == _PROVIDER_MODULE:
                return True
            if tok.endswith("/synth_code/provider.py") or tok == "synth_code/provider.py":
                return True
    return False


def _parse_ps_table(stdout: str) -> tuple[dict[int, int], dict[int, str]]:
    """Parse ``ps -eo pid,ppid,command`` into ``(ppid_by_pid, command_by_pid)``."""
    ppid_by_pid: dict[int, int] = {}
    command_by_pid: dict[int, str] = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        if not (parts[0].isascii() and parts[0].isdigit() and parts[1].isascii() and parts[1].isdigit()):
            continue
        pid = int(parts[0])
        ppid = int(parts[1])
        if pid <= 0:
            continue
        ppid_by_pid[pid] = ppid
        command_by_pid[pid] = parts[2]
    return ppid_by_pid, command_by_pid


def discover_synth_pids(
    root_pid: int | None = None,
    *,
    runner: CommandRunner | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[int, ...]:
    """Discover ``root_pid`` and its descendant Synth runtime/provider PIDs safely.

    Uses ``ps -eo pid,ppid,command`` (injectable via ``runner``) and never matches
    unrelated system processes or arbitrary user tool subprocesses.
    """
    if root_pid is not None:
        _validate_positive_pid(root_pid)
    exec_runner = _default_runner if runner is None else runner
    try:
        completed = exec_runner(_PS_COMMAND, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThrottleStateError(f"process discovery failed: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ThrottleStateError(f"process discovery failed (exit {completed.returncode}): {detail}")

    ppid_by_pid, command_by_pid = _parse_ps_table(completed.stdout)

    if root_pid is None:
        return tuple(sorted(pid for pid, cmd in command_by_pid.items() if _is_synth_process(cmd)))

    children_by_ppid: dict[int, list[int]] = {}
    for pid, ppid in ppid_by_pid.items():
        children_by_ppid.setdefault(ppid, []).append(pid)

    found: list[int] = []
    if root_pid in command_by_pid:
        found.append(root_pid)

    descendants: list[int] = []
    visited: set[int] = {root_pid}
    queue: deque[int] = deque(children_by_ppid.get(root_pid, ()))
    while queue:
        pid = queue.popleft()
        if pid in visited:
            continue
        visited.add(pid)
        if _is_synth_process(command_by_pid.get(pid, "")):
            descendants.append(pid)
        queue.extend(children_by_ppid.get(pid, ()))

    found.extend(sorted(descendants))
    return tuple(found)


def _classify_taskpolicy_failure(returncode: int, stderr: str, stdout: str) -> tuple[PidQosStatus, str]:
    detail = (stderr or stdout).strip()
    lowered = detail.lower()
    if "no such process" in lowered or "esrch" in lowered or "not found" in lowered:
        return PidQosStatus.EXITED, detail or "process exited"
    if "operation not permitted" in lowered or "permission denied" in lowered or "eperm" in lowered:
        return PidQosStatus.PERMISSION_DENIED, detail or "permission denied"
    return PidQosStatus.FAILED, detail or f"taskpolicy exited with {returncode}"


def apply_process_qos(
    pids: Iterable[int],
    *,
    background: bool,
    platform: str | None = None,
    runner: CommandRunner | None = None,
    setpriority_fn: SetPriorityFn | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> QosResult:
    """Apply or remove background QoS across ``pids`` without failing fatally on exited PIDs.

    On macOS (``darwin``), invokes ``/usr/sbin/taskpolicy -b/-B -p <pid>`` (LEDBAT + WMM ``AC_BK``).
    On Linux/other POSIX systems, adjusts process nice via ``os.setpriority`` and degrades
    gracefully when unavailable or unprivileged.
    """
    unique_pids = tuple(dict.fromkeys(_validate_positive_pid(pid) for pid in pids))
    target_platform = sys.platform if platform is None else platform

    if target_platform == "darwin":
        flag = "-b" if background else "-B"
        exec_runner = _default_runner if runner is None else runner
        outcomes: list[PidQosOutcome] = []
        for pid in unique_pids:
            argv = (TASKPOLICY_BIN, flag, "-p", str(pid))
            try:
                completed = exec_runner(argv, timeout)
            except subprocess.TimeoutExpired:
                outcomes.append(PidQosOutcome(pid, PidQosStatus.FAILED, f"taskpolicy timed out after {timeout}s"))
                continue
            except FileNotFoundError:
                outcomes.append(PidQosOutcome(pid, PidQosStatus.FAILED, f"{TASKPOLICY_BIN} not found"))
                continue
            except OSError as exc:
                outcomes.append(PidQosOutcome(pid, PidQosStatus.FAILED, str(exc)))
                continue

            if completed.returncode == 0:
                outcomes.append(PidQosOutcome(pid, PidQosStatus.APPLIED))
            else:
                qos_status, detail = _classify_taskpolicy_failure(
                    completed.returncode, completed.stderr, completed.stdout
                )
                outcomes.append(PidQosOutcome(pid, qos_status, detail))
        return QosResult(background=background, mechanism="macos_taskpolicy", outcomes=tuple(outcomes))

    prio_fn: SetPriorityFn | None = (
        setpriority_fn if setpriority_fn is not None else getattr(os, "setpriority", None)
    )
    if prio_fn is None:
        return QosResult(
            background=background,
            mechanism="unsupported",
            outcomes=tuple(
                PidQosOutcome(pid, PidQosStatus.UNSUPPORTED, f"process QoS unsupported on {target_platform}")
                for pid in unique_pids
            ),
        )

    prio_process = getattr(os, "PRIO_PROCESS", 0)
    target_nice = _POSIX_BACKGROUND_NICE if background else _POSIX_NORMAL_NICE
    outcomes = []
    for pid in unique_pids:
        try:
            prio_fn(prio_process, pid, target_nice)
        except ProcessLookupError:
            outcomes.append(PidQosOutcome(pid, PidQosStatus.EXITED, "process exited"))
        except PermissionError as exc:
            note = "raising priority requires privileges; new workers inherit normal priority" if not background else str(exc)
            outcomes.append(PidQosOutcome(pid, PidQosStatus.PERMISSION_DENIED, note))
        except OSError as exc:
            outcomes.append(PidQosOutcome(pid, PidQosStatus.FAILED, str(exc)))
        else:
            outcomes.append(PidQosOutcome(pid, PidQosStatus.APPLIED))
    return QosResult(background=background, mechanism="posix_setpriority", outcomes=tuple(outcomes))


def state_path(state_dir: Path) -> Path:
    """Return the path to ``throttle.json`` under ``state_dir``."""
    return state_dir / STATE_FILENAME


def _reject_nonfinite(token: str) -> None:
    raise ValueError(f"non-finite JSON number: {token}")


def load_state(state_dir: Path) -> ThrottleState | None:
    """Load persisted ``throttle.json``, returning ``None`` when absent.

    Raises ``ThrottleStateError`` if the file is a symlink, unreadable, or malformed.
    """
    path = state_path(state_dir)
    if path.is_symlink():
        raise ThrottleStateError(f"refusing symlinked throttle state: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ThrottleStateError(f"unable to read throttle state {path}: {exc}") from exc

    try:
        parsed = json.loads(raw, parse_constant=_reject_nonfinite)
    except ValueError as exc:
        raise ThrottleStateError(f"invalid JSON in throttle state {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ThrottleStateError(f"throttle state must be a JSON object: {path}")
    return ThrottleState.from_payload(parsed)


def save_state(state_dir: Path, state: ThrottleState) -> Path:
    """Persist ``state`` atomically to ``<state_dir>/throttle.json``."""
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_path(state_dir)
    if target.is_symlink():
        raise ThrottleStateError(f"refusing symlinked throttle state: {target}")
    encoded = json.dumps(state.to_payload(), indent=2, sort_keys=True, allow_nan=False) + "\n"

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_dir,
            prefix=".throttle.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                exc.add_note(f"temp cleanup failed for {tmp_path}: {cleanup_exc}")
        raise ThrottleStateError(f"unable to persist throttle state {target}: {exc}") from exc
    return target


def parse_throttle_args(raw_args: str) -> tuple[ThrottleAction, ThrottleProfile | None]:
    """Parse ``/throttle`` arguments strictly with no implicit fallback."""
    tokens = raw_args.strip().lower().split()
    if not tokens:
        return ThrottleAction.STATUS, None
    if len(tokens) > 1:
        raise ThrottleRefused(f"Unknown throttle option: {raw_args.strip()!r}. {USAGE}")
    choice = _COMMAND_ALIASES.get(tokens[0])
    if choice is None:
        raise ThrottleRefused(f"Unknown throttle option: {tokens[0]!r}. {USAGE}")
    return choice


def _utc_now(clock: Callable[[], datetime] | None) -> str:
    current = datetime.now(tz=UTC) if clock is None else clock()
    return current.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _format_limits(spec: ProfileSpec) -> list[str]:
    parts: list[str] = []
    if spec.max_concurrent_hint is None:
        parts.append("default concurrency")
    else:
        parts.append(f"max_concurrent={spec.max_concurrent_hint}")
    if spec.inter_turn_pacing_ms > 0:
        parts.append(f"pacing={spec.inter_turn_pacing_ms}ms")
    return parts


def _format_pid_count(count: int) -> str:
    return f"{count} PID" if count == 1 else f"{count} PIDs"


def status(
    state_dir: Path,
    *,
    runtime_pid: int | None = None,
    runner: CommandRunner | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ThrottleCommandResult:
    """Report active throttle profile, live Synth PIDs, and concurrency hints."""
    saved = load_state(state_dir)
    profile = ThrottleProfile.NORMAL if saved is None else saved.profile
    spec = profile_spec(profile)
    live_pids = discover_synth_pids(runtime_pid, runner=runner, timeout=timeout)

    parts = [f"Throttle · {spec.label}", *_format_limits(spec)]
    if spec.background_qos:
        parts.append(f"{_format_pid_count(len(live_pids))} governed")
    else:
        parts.append(f"{_format_pid_count(len(live_pids))} discovered")
    if saved is not None and saved.mechanism:
        parts.append(saved.mechanism)

    return ThrottleCommandResult(
        action=ThrottleAction.STATUS,
        profile=profile,
        status=" · ".join(parts),
        governed_pids=live_pids,
        max_concurrent_hint=spec.max_concurrent_hint,
        inter_turn_pacing_ms=spec.inter_turn_pacing_ms,
        state_path=state_path(state_dir) if saved is not None else None,
    )


def handle_throttle_command(
    raw_args: str,
    *,
    state_dir: Path,
    runtime_pid: int | None = None,
    platform: str | None = None,
    runner: CommandRunner | None = None,
    setpriority_fn: SetPriorityFn | None = None,
    now: Callable[[], datetime] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ThrottleCommandResult:
    """Execute ``/throttle [ARGS]``, apply process QoS, and persist state atomically."""
    action, target_profile = parse_throttle_args(raw_args)

    if action is ThrottleAction.HELP:
        saved = load_state(state_dir)
        current = ThrottleProfile.NORMAL if saved is None else saved.profile
        spec = profile_spec(current)
        help_text = (
            "Throttle · normal (off) · background (on|low|bg, max 2) · "
            f"conserve (strict, max 1, 750ms) · {USAGE}"
        )
        return ThrottleCommandResult(
            action=ThrottleAction.HELP,
            profile=current,
            status=help_text,
            governed_pids=saved.governed_pids if saved is not None else (),
            max_concurrent_hint=spec.max_concurrent_hint,
            inter_turn_pacing_ms=spec.inter_turn_pacing_ms,
            state_path=state_path(state_dir) if saved is not None else None,
        )

    if action is ThrottleAction.STATUS:
        return status(state_dir, runtime_pid=runtime_pid, runner=runner, timeout=timeout)

    assert target_profile is not None
    spec = profile_spec(target_profile)
    discovered = discover_synth_pids(runtime_pid, runner=runner, timeout=timeout)
    qos = apply_process_qos(
        discovered,
        background=spec.background_qos,
        platform=platform,
        runner=runner,
        setpriority_fn=setpriority_fn,
        timeout=timeout,
    )
    persisted = ThrottleState(
        schema_version=SCHEMA_VERSION,
        profile=target_profile,
        governed_pids=qos.applied_pids,
        max_concurrent_hint=spec.max_concurrent_hint,
        inter_turn_pacing_ms=spec.inter_turn_pacing_ms,
        updated_at=_utc_now(now),
        mechanism=qos.mechanism,
    )
    saved_to = save_state(state_dir, persisted)

    parts = [f"Throttle · {spec.label}", *_format_limits(spec)]
    if discovered:
        parts.append(f"applied to {_format_pid_count(len(qos.applied_pids))} ({qos.mechanism})")
    else:
        parts.append("0 live PIDs")
    if qos.exited_pids:
        parts.append(f"{len(qos.exited_pids)} exited")
    if qos.unsupported_pids:
        parts.append(f"{len(qos.unsupported_pids)} unsupported")
    if qos.failed_pids:
        parts.append(f"{len(qos.failed_pids)} failed")

    return ThrottleCommandResult(
        action=ThrottleAction.SET,
        profile=target_profile,
        status=" · ".join(parts),
        governed_pids=qos.applied_pids,
        max_concurrent_hint=spec.max_concurrent_hint,
        inter_turn_pacing_ms=spec.inter_turn_pacing_ms,
        qos=qos,
        state_path=saved_to,
    )
