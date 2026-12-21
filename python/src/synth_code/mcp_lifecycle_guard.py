"""Process-group and state-directory isolation guards for local MCP and test runtimes.

Prevents leaked MCP/test runtime processes on parent exit or state-directory deletion and
enforces strict isolation from the real user ``$HOME`` preferences and credential stores.
"""

from __future__ import annotations

import atexit
import math
import os
import pwd
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

__all__ = [
    "GuardReceipt",
    "IsolationRefusal",
    "OwnedProcessGuard",
    "OwnedRuntimePool",
    "StateDirWatchdog",
    "TerminationReason",
    "build_isolated_env",
    "process_alive",
    "validate_isolated_paths",
]

_AMBIENT_STRIP_KEYS = frozenset(
    {
        "SYNTH_AUTH_FILE",
        "SYNTH_CODE_CUSTOMER_KEY",
        "SYNTH_CODE_INFERENCE_GRANT_FILE",
        "SYNTH_CODE_INFERENCE_SESSION",
        "SYNTH_CODE_STATE_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_DATA_HOME",
    }
)


class IsolationRefusal(ValueError):
    """Typed refusal raised when an isolated runtime would touch real ``$HOME`` or invalid paths."""

    def __init__(self, code: str, cause: str) -> None:
        self.code = code
        self.cause = cause
        super().__init__(f"{code}: {cause}")


class TerminationReason(StrEnum):
    """Explicit lifecycle reason for an owned process's termination."""

    ACTIVE = "active"
    EXITED_NORMALLY = "exited_normally"
    EXPLICIT_STOP = "explicit_stop"
    PARENT_EXITED = "parent_exited"
    STATE_DIR_DELETED = "state_dir_deleted"


@dataclass(frozen=True, slots=True)
class GuardReceipt:
    """Durable summary of one owned runtime's lifecycle and teardown."""

    pid: int
    pgid: int
    state_dir: Path
    isolated_home: Path
    termination_reason: TerminationReason
    returncode: int | None
    cleaned_up: bool


def _real_user_home() -> Path:
    """Resolve the OS account's real home directory even when ``$HOME`` is overridden."""
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            return Path(pw_dir).resolve()
    except KeyError:
        pass
    return Path.home().resolve()


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return None
    return (info.st_dev, info.st_ino)


def process_alive(pid: int) -> bool:
    """Return True when ``pid`` exists and is not yet reaped."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _assert_not_symlink(path: Path, label: str) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as error:
        raise IsolationRefusal("isolated_path_unreadable", f"{label} unreadable: {error}") from error
    if stat.S_ISLNK(info.st_mode):
        raise IsolationRefusal("isolated_path_symlink", f"{label} must not be a symlink: {path}")


def validate_isolated_paths(
    isolated_home: Path,
    state_dir: Path,
    *,
    real_home: Path | None = None,
) -> tuple[Path, Path]:
    """Validate that ``isolated_home`` and ``state_dir`` are real, isolated, non-symlink directories."""
    if not isinstance(isolated_home, Path) or not isinstance(state_dir, Path):
        raise TypeError("isolated_home and state_dir must be Path instances")
    _assert_not_symlink(isolated_home, "isolated_home")
    _assert_not_symlink(state_dir, "state_dir")

    resolved_real = (real_home or _real_user_home()).resolve()
    resolved_home = isolated_home.resolve()
    resolved_state = state_dir.resolve()

    protected_roots = (
        resolved_real / "Library" / "Preferences",
        resolved_real / ".config" / "synth",
    )
    if resolved_home == resolved_real or resolved_real.is_relative_to(resolved_home):
        raise IsolationRefusal(
            "real_home_mutation_refused",
            f"isolated_home {resolved_home} must not equal or enclose real user home {resolved_real}",
        )
    if resolved_state == resolved_real or resolved_real.is_relative_to(resolved_state):
        raise IsolationRefusal(
            "real_home_mutation_refused",
            f"state_dir {resolved_state} must not equal or enclose real user home {resolved_real}",
        )
    for protected in protected_roots:
        if resolved_home == protected or resolved_home.is_relative_to(protected):
            raise IsolationRefusal(
                "real_preferences_mutation_refused",
                f"isolated_home {resolved_home} overlaps protected real home path {protected}",
            )
        if resolved_state == protected or resolved_state.is_relative_to(protected):
            raise IsolationRefusal(
                "real_preferences_mutation_refused",
                f"state_dir {resolved_state} overlaps protected real home path {protected}",
            )
    if _dir_identity(resolved_state) is None:
        raise IsolationRefusal(
            "state_dir_missing",
            f"state_dir must be an existing non-symlink directory: {resolved_state}",
        )
    return resolved_home, resolved_state


def build_isolated_env(
    isolated_home: Path,
    state_dir: Path,
    *,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    real_home: Path | None = None,
) -> dict[str, str]:
    """Construct a subprocess environment strictly confined to ``isolated_home`` and ``state_dir``."""
    resolved_home, resolved_state = validate_isolated_paths(
        isolated_home, state_dir, real_home=real_home
    )
    resolved_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for sub in ("config", "cache", "state", "data", "Library/Preferences"):
        (resolved_home / sub).mkdir(parents=True, exist_ok=True, mode=0o700)

    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k not in _AMBIENT_STRIP_KEYS}
    env.update(
        {
            "HOME": str(resolved_home),
            "XDG_CONFIG_HOME": str(resolved_home / "config"),
            "XDG_CACHE_HOME": str(resolved_home / "cache"),
            "XDG_STATE_HOME": str(resolved_home / "state"),
            "XDG_DATA_HOME": str(resolved_home / "data"),
            "SYNTH_AUTH_FILE": str(resolved_home / "config" / "synth" / "credentials.json"),
            "SYNTH_CODE_STATE_DIR": str(resolved_state),
            "SYNTH_CODE_ISOLATED_RUN": "1",
        }
    )
    if extra_env:
        resolved_real = (real_home or _real_user_home()).resolve()
        for key, value in extra_env.items():
            if key in {"HOME", "SYNTH_AUTH_FILE", "XDG_CONFIG_HOME"}:
                candidate = Path(value).expanduser().resolve()
                if candidate == resolved_real or candidate.is_relative_to(resolved_real / "Library" / "Preferences") or candidate.is_relative_to(resolved_real / ".config" / "synth"):
                    raise IsolationRefusal(
                        "real_home_mutation_refused",
                        f"extra_env[{key!r}] points into protected real user home: {candidate}",
                    )
            env[key] = value
    return env


class StateDirWatchdog:
    """Watches a state directory inode and parent liveness; invokes ``on_trigger`` once."""

    def __init__(
        self,
        state_dir: Path,
        on_trigger: Callable[[TerminationReason], None],
        *,
        parent_pid: int | None = None,
        parent_alive: Callable[[], bool] | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
            raise IsolationRefusal(
                "invalid_poll_interval",
                "poll_interval_seconds must be positive and finite",
            )
        identity = _dir_identity(state_dir)
        if identity is None:
            raise IsolationRefusal(
                "state_dir_missing",
                f"state_dir must exist as a non-symlink directory: {state_dir}",
            )
        self.state_dir = state_dir
        self._expected_identity = identity
        self._on_trigger = on_trigger
        self._parent_pid = parent_pid
        self._parent_alive = parent_alive
        self._poll_interval = poll_interval_seconds
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._triggered: TerminationReason | None = None
        self._thread: threading.Thread | None = None

    @property
    def triggered_reason(self) -> TerminationReason | None:
        with self._lock:
            return self._triggered

    def check_once(self) -> TerminationReason | None:
        """Evaluate state-directory identity and parent liveness once synchronously."""
        with self._lock:
            if self._triggered is not None:
                return self._triggered
        reason: TerminationReason | None = None
        if self._parent_alive is not None:
            if not self._parent_alive():
                reason = TerminationReason.PARENT_EXITED
        elif self._parent_pid is not None:
            if not process_alive(self._parent_pid):
                reason = TerminationReason.PARENT_EXITED
        if reason is None and _dir_identity(self.state_dir) != self._expected_identity:
            reason = TerminationReason.STATE_DIR_DELETED
        if reason is None:
            return None
        should_fire = False
        with self._lock:
            if self._triggered is None:
                self._triggered = reason
                should_fire = True
        if should_fire:
            self._stop.set()
            self._on_trigger(reason)
        return reason

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"state-dir-watchdog-{self.state_dir.name}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.5, self._poll_interval * 10))

    def _run(self) -> None:
        while not self._stop.is_set():
            if self.check_once() is not None:
                return
            self._stop.wait(self._poll_interval)


class OwnedProcessGuard:
    """Supervises one isolated child process group with parent-exit and state-dir teardown."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        *,
        state_dir: Path,
        isolated_home: Path,
        parent_pid: int | None = None,
        parent_alive: Callable[[], bool] | None = None,
        poll_interval_seconds: float = 0.05,
        grace_seconds: float = 1.0,
    ) -> None:
        if not math.isfinite(grace_seconds) or grace_seconds <= 0:
            raise IsolationRefusal("invalid_grace_seconds", "grace_seconds must be positive and finite")
        self.process = process
        self.state_dir = state_dir
        self.isolated_home = isolated_home
        self._grace_seconds = grace_seconds
        self._lock = threading.Lock()
        self._reason: TerminationReason = TerminationReason.ACTIVE
        self._cleaned_up = False
        self._atexit_registered = False
        try:
            self.pgid = os.getpgid(process.pid)
        except ProcessLookupError:
            self.pgid = process.pid
        self.watchdog = StateDirWatchdog(
            state_dir,
            self._on_watchdog_trigger,
            parent_pid=parent_pid,
            parent_alive=parent_alive,
            poll_interval_seconds=poll_interval_seconds,
        )
        self.watchdog.start()
        atexit.register(self._atexit_cleanup)
        self._atexit_registered = True

    @classmethod
    def spawn(
        cls,
        argv: Sequence[str],
        *,
        isolated_home: Path,
        state_dir: Path,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
        real_home: Path | None = None,
        parent_pid: int | None = None,
        parent_alive: Callable[[], bool] | None = None,
        poll_interval_seconds: float = 0.05,
        grace_seconds: float = 1.0,
    ) -> OwnedProcessGuard:
        """Spawn an isolated process in its own session/process group under watchdog custody."""
        if not argv:
            raise IsolationRefusal("empty_argv", "argv must contain at least one element")
        env = build_isolated_env(
            isolated_home,
            state_dir,
            extra_env=extra_env,
            real_home=real_home,
        )
        resolved_home, resolved_state = validate_isolated_paths(
            isolated_home, state_dir, real_home=real_home
        )
        process = subprocess.Popen(
            list(argv),
            cwd=str(cwd) if cwd is not None else str(resolved_home),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        return cls(
            process,
            state_dir=resolved_state,
            isolated_home=resolved_home,
            parent_pid=parent_pid,
            parent_alive=parent_alive,
            poll_interval_seconds=poll_interval_seconds,
            grace_seconds=grace_seconds,
        )

    def _on_watchdog_trigger(self, reason: TerminationReason) -> None:
        self.terminate(reason=reason)

    def _atexit_cleanup(self) -> None:
        self.terminate(reason=TerminationReason.PARENT_EXITED)

    def _unregister_atexit(self) -> None:
        if self._atexit_registered:
            atexit.unregister(self._atexit_cleanup)
            self._atexit_registered = False

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def wait(self, timeout: float | None = None) -> int:
        rc = self.process.wait(timeout=timeout)
        with self._lock:
            if self._reason is TerminationReason.ACTIVE:
                self._reason = TerminationReason.EXITED_NORMALLY
            self._cleaned_up = True
        self.watchdog.stop()
        self._unregister_atexit()
        self._close_pipes()
        return rc

    def _close_pipes(self) -> None:
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def terminate(self, *, reason: TerminationReason = TerminationReason.EXPLICIT_STOP) -> GuardReceipt:
        """Terminate the owned process group (SIGTERM -> grace -> SIGKILL) and reap cleanly."""
        with self._lock:
            if self._cleaned_up:
                return self.receipt()
            if self._reason is TerminationReason.ACTIVE:
                self._reason = (
                    TerminationReason.EXITED_NORMALLY
                    if self.process.poll() is not None
                    else reason
                )
        self.watchdog.stop()
        if self.process.poll() is None:
            try:
                os.killpg(self.pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=self._grace_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait(timeout=max(1.0, self._grace_seconds))
        self._close_pipes()
        self._unregister_atexit()
        with self._lock:
            self._cleaned_up = True
        return self.receipt()

    def receipt(self) -> GuardReceipt:
        return GuardReceipt(
            pid=self.process.pid,
            pgid=self.pgid,
            state_dir=self.state_dir,
            isolated_home=self.isolated_home,
            termination_reason=self._reason,
            returncode=self.process.poll(),
            cleaned_up=self._cleaned_up,
        )

    def __enter__(self) -> OwnedProcessGuard:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.terminate(reason=TerminationReason.EXPLICIT_STOP)


class OwnedRuntimePool:
    """Manages a set of isolated ``OwnedProcessGuard`` runtimes and guarantees zero leaks."""

    def __init__(self) -> None:
        self._guards: list[OwnedProcessGuard] = []

    @property
    def guards(self) -> tuple[OwnedProcessGuard, ...]:
        return tuple(self._guards)

    def spawn(
        self,
        argv: Sequence[str],
        *,
        isolated_home: Path,
        state_dir: Path,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
        real_home: Path | None = None,
        parent_pid: int | None = None,
        parent_alive: Callable[[], bool] | None = None,
        poll_interval_seconds: float = 0.05,
        grace_seconds: float = 1.0,
    ) -> OwnedProcessGuard:
        guard = OwnedProcessGuard.spawn(
            argv,
            isolated_home=isolated_home,
            state_dir=state_dir,
            cwd=cwd,
            extra_env=extra_env,
            real_home=real_home,
            parent_pid=parent_pid,
            parent_alive=parent_alive,
            poll_interval_seconds=poll_interval_seconds,
            grace_seconds=grace_seconds,
        )
        self._guards.append(guard)
        return guard

    def alive_pids(self) -> tuple[int, ...]:
        return tuple(g.process.pid for g in self._guards if g.is_alive() or process_alive(g.process.pid))

    def terminate_all(
        self, *, reason: TerminationReason = TerminationReason.EXPLICIT_STOP
    ) -> tuple[GuardReceipt, ...]:
        return tuple(guard.terminate(reason=reason) for guard in self._guards)

    def __enter__(self) -> OwnedRuntimePool:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.terminate_all(reason=TerminationReason.EXPLICIT_STOP)
