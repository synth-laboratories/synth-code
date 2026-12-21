"""Publish changed job records (OSC 7501) and program resume records (OSC 7577)."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import sys
import time
import weakref
from collections.abc import Callable, Mapping

from .limits import LIMITS

OSC7577_TOKEN_ENV = "OSC7577_TOKEN"
_SEGMENT = re.compile(r"[A-Za-z0-9_.+-]{1,32}")
_OSC7577_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_STATES = {"idle", "working", "blocked", "done", "error", "clear"}

# Process-local (PID-keyed) capture of OSC7577_TOKEN so child processes never inherit it,
# while in-process run switches, clean exits, and same-PID exec reloads keep working.
_CAPTURED_TOKEN: tuple[int, str] | None = None
_ACTIVE_RESUME_STREAMS: weakref.WeakKeyDictionary[object, tuple[int, str]] = (
    weakref.WeakKeyDictionary()
)
_ACTIVE_RESUME_FALLBACK: tuple[int, str] | None = None


class RexProtocolRefused(ValueError):
    """Fail-closed typed refusal when Rex terminal status/resume transport is unsupported."""

    def __init__(self, code: str, stage: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage

    def payload(self) -> dict[str, str]:
        return {"service": "rex", "stage": self.stage, "code": self.code, "detail": str(self)}


def validate_unix_endpoint(server: object) -> str:
    """Validate an explicit isolated `unix://<socket-path>` Rex server endpoint."""
    if type(server) is not str or not server.startswith("unix://"):
        raise RexProtocolRefused(
            "invalid_rex_endpoint",
            "connect",
            "Explicit Rex server endpoint must use a unix://<socket-path> URI.",
        )
    socket_path = server.removeprefix("unix://")
    if not socket_path or any(
        ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in server
    ):
        raise RexProtocolRefused(
            "invalid_rex_endpoint",
            "connect",
            "Explicit Rex server endpoint must name a valid unix://<socket-path> without whitespace or control chars.",
        )
    return server


def _text(value, maximum):
    raw = value.encode("utf-8")
    if len(raw) > maximum or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise ValueError("Invalid Rex terminal text")
    return base64.b64encode(raw).decode("ascii")


def status(state, identity=None, *, title=None, progress=None, permission=False):
    if state not in _STATES:
        raise ValueError("Invalid Rex state")
    fields = [f"state={state}", "app=synth-code"]
    if identity is not None:
        parts = identity.split("/")
        if (
            len(identity) > 128
            or len(parts) > 8
            or not all(_SEGMENT.fullmatch(p) for p in parts)
        ):
            raise ValueError("Invalid Rex record id")
        fields.append(f"id={identity}")
    if title is not None:
        fields.append("title=" + _text(title, 192))
    if progress is not None:
        if type(progress) is not int or not 0 <= progress <= 100:
            raise ValueError("Invalid Rex progress")
        fields.append(f"progress={progress}")
    if permission and state == "blocked":
        fields.append("kind=permission")
    return "\x1b]7501;" + ":".join(fields) + "\x1b\\"


def _valid_token(token: object) -> bool:
    return isinstance(token, str) and bool(_OSC7577_TOKEN.fullmatch(token))


def _valid_process_identity(pid: object, timestamp: object) -> bool:
    return (
        type(pid) is int
        and 0 < pid < 2**31
        and type(timestamp) is int
        and 0 < timestamp < 2**63
    )


def _valid_program(program: str) -> bool:
    if not program or program in {".", ".."}:
        return False
    if "/" in program:
        return program.startswith("/") and not program.endswith("/")
    return True


def scrub_osc7577_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``env`` (defaulting to ``os.environ``) without ``OSC7577_TOKEN``."""
    source = os.environ if env is None else env
    return {key: value for key, value in source.items() if key != OSC7577_TOKEN_ENV}


def _captured_osc7577_token() -> str | None:
    if _CAPTURED_TOKEN is not None and _CAPTURED_TOKEN[0] == os.getpid():
        return _CAPTURED_TOKEN[1]
    return None


def capture_osc7577_token() -> str | None:
    """Pop ``OSC7577_TOKEN`` from ``os.environ`` into PID-scoped memory so children cannot inherit it."""
    global _CAPTURED_TOKEN
    pid = os.getpid()
    raw = os.environ.pop(OSC7577_TOKEN_ENV, None)
    if raw is not None:
        if _valid_token(raw):
            _CAPTURED_TOKEN = (pid, raw)
            return raw
        if _CAPTURED_TOKEN is not None and _CAPTURED_TOKEN[0] == pid:
            _CAPTURED_TOKEN = None
        return None
    if _CAPTURED_TOKEN is not None:
        if _CAPTURED_TOKEN[0] == pid:
            return _CAPTURED_TOKEN[1]
        _CAPTURED_TOKEN = None
    return None


def reload_osc7577_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build an exec environment for same-PID reload, restoring a captured ``OSC7577_TOKEN``."""
    result = scrub_osc7577_env(env)
    source = os.environ if env is None else env
    raw = source.get(OSC7577_TOKEN_ENV)
    token = raw if _valid_token(raw) else _captured_osc7577_token()
    if token is not None:
        result[OSC7577_TOKEN_ENV] = token
    return result


def _reset_osc7577_state() -> None:
    """Reset process-local OSC 7577 tracking state (for test isolation)."""
    global _CAPTURED_TOKEN, _ACTIVE_RESUME_FALLBACK
    _CAPTURED_TOKEN = None
    _ACTIVE_RESUME_STREAMS.clear()
    _ACTIVE_RESUME_FALLBACK = None


def _get_active_resume(stream: object, pid: int, token: str) -> bool:
    try:
        return _ACTIVE_RESUME_STREAMS.get(stream) == (pid, token)
    except TypeError:
        return _ACTIVE_RESUME_FALLBACK == (pid, token)


def _set_active_resume(stream: object, pid: int, token: str) -> None:
    global _ACTIVE_RESUME_FALLBACK
    try:
        _ACTIVE_RESUME_STREAMS[stream] = (pid, token)
    except TypeError:
        _ACTIVE_RESUME_FALLBACK = (pid, token)


def _clear_active_resume(stream: object, pid: int, token: str) -> None:
    global _ACTIVE_RESUME_FALLBACK
    try:
        if _ACTIVE_RESUME_STREAMS.get(stream) == (pid, token):
            _ACTIVE_RESUME_STREAMS.pop(stream, None)
    except TypeError:
        if _ACTIVE_RESUME_FALLBACK == (pid, token):
            _ACTIVE_RESUME_FALLBACK = None


def resume(argv, token, pid, timestamp, *, cwd=None):
    if (
        not _valid_token(token)
        or not isinstance(argv, (tuple, list))
        or not 1 <= len(argv) <= LIMITS.rex_resume_argv_max
        or not all(isinstance(arg, str) for arg in argv)
        or not _valid_program(argv[0])
        or not _valid_process_identity(pid, timestamp)
    ):
        raise ValueError("Invalid Rex resume request")
    body = f"pid={pid}:time={timestamp}:argv=" + ",".join(
        _text(arg, 2048) for arg in argv
    )
    if cwd is not None:
        if not isinstance(cwd, (str, os.PathLike)):
            raise ValueError("Invalid Rex resume request")
        cwd_str = os.fspath(cwd)
        if not isinstance(cwd_str, str) or not cwd_str or not os.path.isabs(cwd_str):
            raise ValueError("Invalid Rex resume request")
        body += ":cwd=" + _text(cwd_str, 2048)
    mac = hashlib.sha256((body + ":" + token).encode()).hexdigest()
    report = f"\x1b]7577;{body}:mac={mac}\x1b\\"
    if len(report) > 2048:
        raise ValueError("Rex resume command exceeds protocol limit")
    return report


def resume_clear(token, pid, timestamp):
    if not _valid_token(token) or not _valid_process_identity(pid, timestamp):
        raise ValueError("Invalid Rex resume request")
    body = f"pid={pid}:time={timestamp}:clear=1"
    mac = hashlib.sha256((body + ":" + token).encode()).hexdigest()
    report = f"\x1b]7577;{body}:mac={mac}\x1b\\"
    if len(report) > 2048:
        raise ValueError("Rex resume command exceeds protocol limit")
    return report


def _record_id(plugin, source):
    if not _SEGMENT.fullmatch(source):
        source = hashlib.sha256(source.encode()).hexdigest()[:32]
    return f"{plugin}/{source}"


def resume_run_args(run):
    if not isinstance(run, str) or not run:
        raise ValueError("Invalid Rex resume run")
    # Rex preview.25 trusts identifiers and UUIDs. Preserve the readable form
    # for both, and encode other supported labels as two bounded identifiers.
    if "-" not in run or re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", run
    ):
        return ["--run", run]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", run):
        raise ValueError("Invalid Rex resume run")
    return [
        "--rex-run-hex",
        "r" + run[:48].encode().hex(),
        "r" + run[48:].encode().hex(),
    ]


def decode_resume_run(parts):
    if not all(re.fullmatch(r"r(?:[a-f0-9]{2}){0,48}", part) for part in parts):
        raise ValueError("Invalid Rex resume run")
    run = bytes.fromhex("".join(part[1:] for part in parts)).decode("ascii")
    if resume_run_args(run) != ["--rex-run-hex", *parts]:
        raise ValueError("Invalid Rex resume run")
    return run


def _build_resume_argv(client, endpoint: str | None, *, display_block=None, cwd=None) -> list[str]:
    prefix = [
        "synth-code",
        *(("--rex-server", endpoint) if endpoint is not None else ()),
        "--state",
        str(client.state.resolve()),
        *resume_run_args(client.run),
    ]
    if display_block is None:
        return [*prefix, "attach"]
    if (not isinstance(display_block, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", display_block)
            or not cwd or not os.path.isabs(cwd)):
        raise ValueError("Invalid Rex display identity")
    # A display is attach-only. It cannot recreate a dismissed block or a run.
    return [*prefix, "--offline", "--workspace", os.fspath(cwd), "side-angel", "display", "--block", display_block]


class ProgramStatus:
    def __init__(
        self,
        stream,
        *,
        server: str | None = None,
        status_enabled: bool = True,
        resume_token: str | None = None,
        resume_argv: tuple[str, ...] | list[str] | None = None,
        resume_cwd: str | os.PathLike[str] | None = None,
        resume_builder: Callable[[], list[str]] | None = None,
    ):
        self.stream = stream
        self.previous = {}
        self.server = server
        self.status_enabled = status_enabled
        self._resume_token = resume_token if _valid_token(resume_token) else None
        self._resume_argv = None if resume_argv is None else tuple(resume_argv)
        self._resume_cwd = resume_cwd
        self._resume_builder = resume_builder
        self._resume_reported = False

    @property
    def resume_enabled(self) -> bool:
        return self._resume_token is not None and (
            self._resume_argv is not None or self._resume_builder is not None
        )

    @property
    def resume_reported(self) -> bool:
        return self._resume_reported

    @classmethod
    def connect(
        cls,
        client,
        *,
        server: str | None = None,
        cwd: str | os.PathLike[str] | None = None,
        platform: str | None = None,
        environ: Mapping[str, str] | None = None,
        stream=None,
        is_tty: bool | None = None,
        display_block: str | None = None,
    ):
        explicit_env = environ is not None
        env = os.environ if environ is None else environ
        target_platform = sys.platform if platform is None else platform
        out = sys.stdout if stream is None else stream
        tty = out.isatty() if is_tty is None else is_tty
        endpoint = None if server is None else validate_unix_endpoint(server)
        in_rex = env.get("TERM_PROGRAM") == "rex" and bool(env.get("REX_BLOCK"))
        if target_platform != "darwin":
            if endpoint is not None:
                if not target_platform.startswith("linux"):
                    raise RexProtocolRefused(
                        "unsupported_platform",
                        "connect",
                        f"Rex status and resume require macOS or Linux with an explicit unix:// endpoint via --rex-server (got {target_platform}).",
                    )
            elif in_rex:
                raise RexProtocolRefused(
                    "unsupported_platform",
                    "connect",
                    "Ambient desktop Rex resume requires macOS; on non-macOS hosts pass an explicit isolated unix:// endpoint via --rex-server (or server=).",
                )
        status_enabled = in_rex or endpoint is not None
        raw_token = (
            env.get(OSC7577_TOKEN_ENV)
            if explicit_env
            else (env.get(OSC7577_TOKEN_ENV) or _captured_osc7577_token())
        )
        token = raw_token if _valid_token(raw_token) else None
        if not tty:
            return None
        if not status_enabled and token is None:
            return None
        if not explicit_env and OSC7577_TOKEN_ENV in os.environ:
            captured = capture_osc7577_token()
            token = captured if _valid_token(captured) else None
        feed = cls(
            out,
            server=endpoint,
            status_enabled=status_enabled,
            resume_token=token,
            resume_cwd=cwd,
            resume_builder=lambda: _build_resume_argv(client, endpoint, display_block=display_block, cwd=cwd),
        )
        if feed.resume_enabled:
            feed.report_resume()
        return feed

    def _has_active_resume(self, pid: int) -> bool:
        if self._resume_token is None:
            return False
        return self._resume_reported or _get_active_resume(
            self.stream, pid, self._resume_token
        )

    def _write_frame(self, frame: str) -> bool:
        try:
            self.stream.write(frame)
            self.stream.flush()
        except OSError:
            return False
        return True

    def report_resume(self) -> bool:
        """Emit (or refresh) the signed OSC 7577 resume report for this process.

        If building or encoding the resume command fails (for example, an unrepresentable
        path or frame exceeding 2048 bytes), any prior active report for this PID is
        cleared with ``clear=1`` so stale state is never resurrected.
        """
        if not self.resume_enabled or self._resume_token is None:
            return False
        pid = os.getpid()
        now = int(time.time())
        try:
            argv = (
                self._resume_builder()
                if self._resume_builder is not None
                else list(self._resume_argv or ())
            )
            report = resume(
                argv, self._resume_token, pid, now, cwd=self._resume_cwd
            )
        except ValueError:
            if self._has_active_resume(pid):
                self.clear_resume()
            return False
        if not self._write_frame(report):
            return False
        self._resume_reported = True
        _set_active_resume(self.stream, pid, self._resume_token)
        return True

    def clear_resume(self) -> bool:
        """Emit a signed OSC 7577 ``clear=1`` frame if a report is active; idempotent."""
        if self._resume_token is None:
            return False
        pid = os.getpid()
        if not self._has_active_resume(pid):
            return False
        try:
            frame = resume_clear(self._resume_token, pid, int(time.time()))
        except ValueError:
            return False
        written = self._write_frame(frame)
        self._resume_reported = False
        _clear_active_resume(self.stream, pid, self._resume_token)
        return written

    def close_cleanly(self) -> None:
        """Clear active OSC 7577 resume state and OSC 7501 status records on intentional exit."""
        self.clear_resume()
        if self.status_enabled and self.previous:
            clears = [status("clear", key) for key in self.previous]
            self.previous = {}
            self._write_frame("".join(clears))

    def update(self, sources, blocked):
        if not self.status_enabled:
            return
        current = {}
        for name, source in sources.items():
            if not source.pack.launch_receipts:
                continue
            data = source.fact | source.live
            phase = str(data.get("status", "")).lower()
            if phase in {
                "",
                "idle",
                "completed",
                "finished",
                "succeeded",
                "cancelled",
                "stopped",
                "done",
            }:
                continue
            state = {
                "failed": "error",
                "error": "error",
                "timed_out": "error",
                "launch_failed": "error",
                "in_doubt": "blocked",
                "blocked": "blocked",
            }.get(phase, "working")
            done, total = data.get("completed"), data.get("total")
            if source.pack.manifest.id == "glyph":
                done, total = data.get("ended"), data.get("planned")
            progress = None
            if (
                type(done) is int
                and type(total) is int
                and 0 <= done <= total
                and total
            ):
                progress = 100 * done // total
            identity = _record_id(source.pack.manifest.id, name)
            current[identity] = status(state, identity, progress=progress)
        root = "blocked" if blocked else "working" if current else "idle"
        current[None] = status(root, permission=blocked)
        changes = [
            status("clear", key) for key in self.previous.keys() - current.keys()
        ]
        changes.extend(
            report
            for key, report in current.items()
            if self.previous.get(key) != report
        )
        if changes:
            self.stream.write("".join(changes))
            self.stream.flush()
        self.previous = current
