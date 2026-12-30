"""Live Engine v2 daemon event and stream pump for `PushBridgeServer` (`push.v1`).

Bridges a dedicated Engine v2 daemon subscription socket (`agent.sock` / `view.sock`)
and automation changes into `PushBridgeServer` with bounded coalescing,
monotonic cursor tracking, bounded reconnect backoff, explicit resync, and clean teardown.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ..automation_session import READ_ERRORS, TemperSessionController
from ..history_wire import owner_steer_record
from ..limits import LIMITS
from ..plugins_ui.refusals import CHANGE_ERRORS
from ..transport import CommandCapacity, Connection
from ..turn_phase import owner_steering
from ..versioning import HOST_RELEASE
from .bridge_stream import PushBridgeServer
from .storage import canonical

if TYPE_CHECKING:
    from ..plugins_ui.controller import PluginsUIController

__all__ = ("DaemonPushPump", "DaemonTarget", "PumpConfig", "daemon_target_from_local", "summarize_journal_event", "translate_live_frame")

_CLIENT_CAPABILITIES: Final[tuple[str, ...]] = ("subscribe", "live_frames", "multiplexed_commands")
_URGENT_EVENT_KINDS: Final[frozenset[str]] = frozenset({
    "agent.notice", "agent.profile.applied", "agent.resumed", "agent.stalled", "approval.refused", "approval.requested", "effect.approved",
    "effect.denied", "effect.deferred", "effect.superseded", "effect.approval.refused", "message.completed", "model/updated", "monitor.evidence.revised", "monitor.fired",
    "panel.fresh", "panel.stale", "panel.updated", "portal.changed", "row.set_aside", "tool.approval_pending",
    "input.steer_step_included", "input.steered", "turn.finished", "turn.reserved",
    "turn.steer_refused", "view.changed",
})
_SCALAR_PAYLOAD_KEYS: Final[tuple[str, ...]] = (
    "id", "role", "provider", "model", "state", "status", "effect_id", "decision", "verdict", "target",
    "path", "rename_to", "from", "to", "node", "level", "panel_id", "view_id", "source", "op", "badge",
    "portal_id", "change", "revision", "monitor_id", "owner", "occurrence_id", "key", "tool_id",
    "tool_kind", "message_id", "phase", "stream_final", "server", "event_id", "method", "reason", "code",
)
_CATEGORY_PREFIXES: Final[tuple[tuple[str, str], ...]] = (
    ("turn.", "turn"), ("approval.", "approval"), ("effect.", "approval"), ("agent.", "agent"),
    ("node.", "agent"), ("view.", "view"), ("panel.", "view"), ("portal.", "portal"), ("monitor.", "monitor"),
    ("wake.", "monitor"), ("tool.", "tool"), ("message.", "message"), ("reasoning.", "message"),
    ("input.", "input"), ("file.", "file"), ("mcp.", "mcp"), ("model/", "model"),
)
_DELTA_SPEC: Final[Mapping[str, tuple[str, str, str]]] = {
    "message.delta": ("message_id", "text", ""),
    "reasoning.delta": ("item", "text", "reasoning:"),
    "tool.output": ("tool_id", "chunk", "tool:"),
}


@dataclass(frozen=True, slots=True)
class PumpConfig:
    """Explicit bounded coalescing, polling, backoff, and teardown limits."""

    coalesce_window_seconds: float = 0.025
    max_coalesced_changes: int = LIMITS.client_subscription_batch_events
    max_batch_bytes: int = 131_072
    max_field_chars: int = 512
    initial_backoff_seconds: float = LIMITS.daemon_connect_retry_seconds
    max_backoff_seconds: float = float(LIMITS.client_reconnect_backoff_max_seconds)
    list_read_seconds: float = LIMITS.journal_poll_seconds
    hello_timeout_seconds: float = float(LIMITS.client_hello_timeout_seconds)
    subscribe_timeout_seconds: float = float(LIMITS.client_subscribe_timeout_seconds)
    shutdown_join_seconds: float = 3.0

    def __post_init__(self) -> None:
        if self.coalesce_window_seconds < 0 or self.list_read_seconds <= 0 or self.shutdown_join_seconds <= 0:
            raise ValueError("invalid pump timing bounds")
        if (type(self.max_coalesced_changes) is not int or self.max_coalesced_changes < 1
                or type(self.max_batch_bytes) is not int or self.max_batch_bytes < 1024
                or type(self.max_field_chars) is not int or self.max_field_chars < 16):
            raise ValueError("invalid pump batch/field bounds")
        if self.initial_backoff_seconds <= 0 or self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("backoff bounds must satisfy 0 < initial <= max")


@dataclass(frozen=True, slots=True)
class DaemonTarget:
    """Connection parameters for a dedicated Engine v2 daemon subscription socket."""

    state: Path
    run: str
    version: int = 2
    viewer: Any = None

    @property
    def socket_path(self) -> Path:
        return self.state / ("view.sock" if self.viewer is not None else "agent.sock")


def daemon_target_from_local(local: Any) -> DaemonTarget | None:
    """Extract a `DaemonTarget` from a companion `Local` context when backed by a daemon."""
    client = getattr(local, "client", None)
    state, run = getattr(client, "state", None), getattr(client, "run", None)
    if not isinstance(run, str) or not run or not isinstance(state, (Path, str)) or (isinstance(state, str) and not state):
        return None
    raw_version = getattr(client, "version", 2)
    version = raw_version if type(raw_version) is int and raw_version > 0 else 2
    return DaemonTarget(state=Path(state).absolute(), run=run, version=version, viewer=getattr(client, "viewer", None))


def _clip(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"

def summarize_journal_event(event: Mapping[str, Any], *, max_field_chars: int = 512) -> dict[str, Any]:
    """Translate one Engine v2 journal event into a compact, bounded `changes` item."""
    kind = str(event["kind"])
    cat = "approval" if kind == "tool.approval_pending" else next((c for p, c in _CATEGORY_PREFIXES if kind.startswith(p)), "other")
    summary: dict[str, Any] = {"seq": event["seq"], "kind": kind, "category": cat}
    for header in ("turn", "actor", "at"):
        if isinstance((value := event.get(header)), str) and value:
            summary[header] = _clip(value, max_field_chars)
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return summary
    for field in _SCALAR_PAYLOAD_KEYS:
        value = payload.get(field)
        if isinstance(value, bool) or type(value) is int:
            summary[field] = value
        elif isinstance(value, str) and value:
            summary[field] = _clip(value, max_field_chars)
    outcome = payload.get("outcome")
    outcome_kind = outcome.get("kind") if isinstance(outcome, Mapping) else outcome
    if isinstance(outcome_kind, str) and outcome_kind:
        summary["outcome"] = _clip(outcome_kind, max_field_chars)
    change_obj = payload.get("change")
    if isinstance(change_obj, Mapping) and isinstance(change_obj.get("op"), str) and change_obj["op"]:
        summary["op"] = _clip(change_obj["op"], max_field_chars)
    if (record := owner_steer_record(event)) is not None:
        summary["operation"] = _clip(record.operation, max_field_chars)
        summary["steering_status"] = record.status.desktop_value
        summary["delivery"] = "turn_only"
        if kind == "input.steer_step_included":
            for field in ("step", "requested_seq"):
                if type(payload.get(field)) is int:
                    summary[field] = payload[field]
    if kind == "turn.reserved" and "state" not in summary:
        summary["state"] = "running"
        if (capability := owner_steering(payload)) is not None:
            summary["owner_steering"] = capability
    elif kind == "turn.finished" and "state" not in summary and "outcome" in summary:
        summary["state"] = summary["outcome"]
    return summary


def translate_live_frame(
    frame: object, *, default_turn: str | None = None, allow_snapshot: bool = True,
) -> list[tuple[str, str, int, str]]:
    """Translate an Engine v2 `live` frame into `(turn, message, offset, text)` tuples."""
    if not isinstance(frame, Mapping) or not isinstance(frame.get("kind"), str) or not frame["kind"]:
        return []
    kind = frame["kind"]
    raw_turn = frame.get("turn")
    turn = raw_turn if isinstance(raw_turn, str) and raw_turn else default_turn
    if kind == "turn.live_snapshot":
        streams = frame.get("streams") if allow_snapshot and turn else None
        if not isinstance(streams, list):
            return []
        return [item for entry in streams for item in translate_live_frame(entry, default_turn=turn, allow_snapshot=False)]
    if kind in _DELTA_SPEC:
        id_key, text_key, prefix = _DELTA_SPEC[kind]
        stream_id, offset, text = frame.get(id_key), frame.get("offset"), frame.get(text_key)
        if turn and isinstance(stream_id, str) and stream_id and type(offset) is int and offset >= 0 and isinstance(text, str) and text:
            return [(turn, f"{prefix}{stream_id}", offset, text)]
        return []
    if kind == "turn.progress":
        label = frame.get("label")
        return [(turn, "progress", 0, label)] if turn and isinstance(label, str) and label else []
    if kind == "turn.retrying":
        fault = frame.get("fault")
        ids = fault.get("ids") if isinstance(fault, Mapping) else None
        retry_turn = turn or (ids.get("turn") if isinstance(ids, Mapping) and isinstance(ids.get("turn"), str) else None)
        if not retry_turn:
            return []
        attempt, limit = frame.get("attempt"), frame.get("limit")
        label = f"Retrying {attempt}/{limit}…" if type(attempt) is int and attempt > 0 and type(limit) is int and limit >= attempt else "Retrying…"
        return [(retry_turn, "retrying", 0, label)]
    if kind in {"view.changed", "source.frame", "source.health"} and isinstance((source := frame.get("source")), str) and source:
        view_id = frame.get("view_id")
        return [(f"source:{source}", view_id if isinstance(view_id, str) and view_id else kind, 0, kind)]
    return []


def _close_attempt(conn: Connection | None, stop_sig: threading.Event | None) -> None:
    if stop_sig is not None:
        stop_sig.set()
    if conn is not None:
        conn.close()


class DaemonPushPump:
    """Bounded background pump forwarding live daemon events, streams and automation changes."""

    def __init__(
        self, server: PushBridgeServer, *, target: DaemonTarget | None = None,
        automations: TemperSessionController | None = None, plugins: PluginsUIController | None = None,
        config: PumpConfig | None = None,
        connection_factory: Callable[[DaemonTarget], Connection] | None = None,
    ) -> None:
        self._server, self._target = server, target
        self._config = config or PumpConfig()
        self._connection_factory = connection_factory or (lambda t: Connection(t.socket_path, t.run, t.viewer, t.version))
        self._cond = threading.Condition()
        self._closed = self._subscribed = self._resync_paused = False
        self._generation = self._daemon_cursor = self._published_cursor = 0
        self._pending_changes: list[dict[str, Any]] = []
        self._pending_after = self._pending_through = self._pending_bytes = 0
        self._pending_since: float | None = None
        self._active_conn: Connection | None = None
        self._attempt_stop: threading.Event | None = None
        self._daemon_thread = self._watch_thread = None
        # Each list has its own thread: a slow read must not hold back the journal frames or the other list.
        self._lists: dict[str, Callable[[], object]] = {}
        if automations is not None:
            self._lists["automations"] = partial(self._read_automations, automations)
        if plugins is not None:
            self._lists["plugins"] = partial(self._read_plugins, plugins)
        self._list_threads: dict[str, threading.Thread] = {}
        self.plugin_errors = 0
        self.reconnect_count = self.changes_frames_published = self.events_forwarded = 0
        self.live_frames_published = self.resyncs_triggered = self.automation_reads = self.automation_errors = 0
        self.last_error: BaseException | None = None

    @property
    def cursor(self) -> int:
        with self._cond: return self._published_cursor

    @property
    def is_active(self) -> bool:
        with self._cond: return self._subscribed and not self._closed

    def subscribe(self, after: int = 0) -> None: self._anchor(after, require_subscribed=False)
    def acknowledge_resync(self, cursor: int) -> None: self._anchor(cursor, require_subscribed=True)
    def unsubscribe(self) -> None: self._stop(permanent=False)
    def close(self) -> None: self._stop(permanent=True)

    def _anchor(self, cursor: int, *, require_subscribed: bool) -> None:
        if type(cursor) is not int or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        with self._cond:
            if self._closed or (require_subscribed and not self._subscribed):
                return
            self._daemon_cursor = self._published_cursor = cursor
            self._resync_paused, self._subscribed = False, True
            self._clear_pending_locked()
            self._generation += 1
            old_conn, self._active_conn = self._active_conn, None
            old_stop, self._attempt_stop = self._attempt_stop, None
            if self._watch_thread is None or not self._watch_thread.is_alive():
                self._watch_thread = threading.Thread(target=self._watch_loop, name="bridge-pump-watch", daemon=True)
                self._watch_thread.start()
            for name, read in self._lists.items():
                running = self._list_threads.get(name)
                if running is None or not running.is_alive():
                    started = threading.Thread(target=self._list_loop, args=(read,), name=f"bridge-pump-{name}", daemon=True)
                    self._list_threads[name] = started
                    started.start()
            if self._target is not None and (self._daemon_thread is None or not self._daemon_thread.is_alive()):
                self._daemon_thread = threading.Thread(target=self._daemon_loop, name="bridge-daemon-pump", daemon=True)
                self._daemon_thread.start()
            self._cond.notify_all()
        _close_attempt(old_conn, old_stop)

    def _stop(self, *, permanent: bool) -> None:
        with self._cond:
            self._closed = self._closed or permanent
            self._subscribed = self._resync_paused = False
            self._clear_pending_locked()
            self._generation += 1
            conn, self._active_conn = self._active_conn, None
            stop_sig, self._attempt_stop = self._attempt_stop, None
            threads = (self._daemon_thread, self._watch_thread, *self._list_threads.values())
            self._daemon_thread = self._watch_thread = None
            self._list_threads = {}
            self._cond.notify_all()
        _close_attempt(conn, stop_sig)
        current, deadline = threading.current_thread(), time.monotonic() + self._config.shutdown_join_seconds
        for thread in threads:
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=max(0.05, deadline - time.monotonic()))

    def _active_gen_locked(self, gen: int) -> bool:
        return not self._closed and self._subscribed and self._generation == gen and not self._resync_paused

    def _clear_pending_locked(self) -> None:
        self._pending_changes.clear()
        self._pending_after = self._pending_through = self._pending_bytes = 0
        self._pending_since = None

    def _flush_pending_locked(self) -> bool:
        if not self._pending_changes:
            return True
        after, through, batch = self._pending_after, self._pending_through, list(self._pending_changes)
        self._clear_pending_locked()
        if self._server.publish_changes(after=after, through=through, changes=batch):
            self._published_cursor = through
            self.changes_frames_published += 1
            return True
        if self._server.outbound.resync_required:
            self._resync_paused = True
        return False

    def _trigger_resync_locked(self, reason: str) -> None:
        self._clear_pending_locked()
        self._resync_paused = True
        self.resyncs_triggered += 1
        self._server.trigger_resync(reason)

    def _daemon_loop(self) -> None:
        assert self._target is not None
        target, delay, connected = self._target, self._config.initial_backoff_seconds, None
        while True:
            with self._cond:
                while not self._closed and self._subscribed and self._resync_paused:
                    self._cond.wait()
                if self._closed or not self._subscribed:
                    return
                gen, start_cursor, attempt_stop = self._generation, self._daemon_cursor, threading.Event()
                self._attempt_stop = attempt_stop
            conn: Connection | None = None
            try:
                conn = self._connection_factory(target)
                with self._cond:
                    if not self._active_gen_locked(gen):
                        conn.close()
                        continue
                    self._active_conn = conn
                self._handshake_and_subscribe(conn, start_cursor)
                connected = gen
                while not attempt_stop.is_set() and (frame := conn.next_push(attempt_stop)) is not None:
                    if not self._dispatch_push_frame(frame, gen=gen, run=target.run):
                        break
                    if frame.get("type") in {"event", "caught_up"}:
                        delay = self._config.initial_backoff_seconds
            except (OSError, TimeoutError, ValueError, RuntimeError, CommandCapacity) as error:
                with self._cond:
                    if self._generation == gen and self._subscribed and not self._closed:
                        self.last_error = error
                absent = isinstance(error, (FileNotFoundError, ConnectionRefusedError))
                if connected == gen and absent and delay == self._config.max_backoff_seconds:
                    # Not a restart: the runtime is gone. Without a word the app shows its last turn as running for good.
                    self._resync_for_gen(gen, "runtime_gone")
            finally:
                with self._cond:
                    if self._active_gen_locked(gen):
                        self._flush_pending_locked()
                    if self._active_conn is conn: self._active_conn = None
                    if self._attempt_stop is attempt_stop: self._attempt_stop = None
                if conn is not None: conn.close()
            with self._cond:
                if self._closed or not self._subscribed: return
                if self._generation != gen or self._resync_paused:
                    delay = self._config.initial_backoff_seconds
                    continue
                self.reconnect_count += 1
                self._cond.wait_for(
                    lambda gen=gen: self._closed or not self._subscribed or self._generation != gen, timeout=delay
                )
                delay = min(delay * 2.0, self._config.max_backoff_seconds)

    def _handshake_and_subscribe(self, conn: Connection, after: int) -> None:
        hello = conn.request("initialize", {"client_version": HOST_RELEASE, "capabilities": list(_CLIENT_CAPABILITIES)}, timeout=self._config.hello_timeout_seconds)
        meta = hello.get("result") if isinstance(hello, Mapping) and hello.get("ok") is True else None
        if not isinstance(meta, Mapping) or meta.get("schema") != 2 or "subscribe" not in (meta.get("capabilities") or ()):
            raise ConnectionError("daemon_v2_subscribe_unsupported")
        sub = conn.request("subscribe", {"after": after}, timeout=self._config.subscribe_timeout_seconds)
        if not isinstance(sub, Mapping) or sub.get("ok") is not True:
            raise ConnectionError("daemon_subscribe_refused")

    def _resync_for_gen(self, gen: int, reason: str) -> bool:
        with self._cond:
            if self._active_gen_locked(gen):
                self._trigger_resync_locked(reason)
        return False

    def _dispatch_push_frame(self, frame: Mapping[str, Any], *, gen: int, run: str) -> bool:
        kind = frame.get("type")
        if kind == "event":
            return self._handle_event(frame, gen=gen, run=run)
        if kind == "caught_up":
            seq = frame.get("seq")
            with self._cond:
                if not self._active_gen_locked(gen):
                    return False
                if type(seq) is int and seq != self._daemon_cursor:
                    self._trigger_resync_locked("daemon_cursor_rewound" if seq < self._daemon_cursor else "daemon_cursor_gap")
                    return False
                return self._flush_pending_locked()
        if kind == "live":
            if chunks := translate_live_frame(frame.get("frame")):
                with self._cond:
                    if self._active_gen_locked(gen):
                        for turn, message, offset, text in chunks:
                            if self._server.publish_live(turn=turn, message=message, offset=offset, text=text):
                                self.live_frames_published += 1
            return True
        if kind == "lagged":
            return self._resync_for_gen(gen, "daemon_lagged")
        if kind == "refused":
            detail = frame.get("refusal") or frame.get("fault") or {}
            if isinstance(detail, Mapping) and detail.get("retryable") is True:
                raise ConnectionError("daemon_subscription_retryable_refusal")
            return self._resync_for_gen(gen, "daemon_subscription_refused")
        return True

    def _handle_event(self, frame: Mapping[str, Any], *, gen: int, run: str) -> bool:
        event = frame.get("event")
        if (not isinstance(event, Mapping) or event.get("run") != run or type(event.get("seq")) is not int
                or not isinstance(event.get("kind"), str) or not event["kind"] or not isinstance(event.get("payload"), Mapping)):
            raise ConnectionError("invalid_daemon_event")
        seq, kind = event["seq"], event["kind"]
        summary = summarize_journal_event(event, max_field_chars=self._config.max_field_chars)
        summary_bytes = len(canonical(summary)) + 2
        with self._cond:
            if not self._active_gen_locked(gen):
                return False
            if seq <= self._daemon_cursor:
                return True
            if seq != self._daemon_cursor + 1:
                self._trigger_resync_locked("daemon_cursor_gap")
                return False
            if self._pending_changes and (len(self._pending_changes) >= self._config.max_coalesced_changes or self._pending_bytes + summary_bytes > self._config.max_batch_bytes) and not self._flush_pending_locked():
                return False
            if not self._pending_changes:
                self._pending_after, self._pending_since = self._published_cursor, time.monotonic()
            self._pending_changes.append(summary)
            self._pending_through = self._daemon_cursor = seq
            self._pending_bytes += summary_bytes
            self.events_forwarded += 1
            if kind in _URGENT_EVENT_KINDS or len(self._pending_changes) >= self._config.max_coalesced_changes or self._pending_bytes >= self._config.max_batch_bytes or self._config.coalesce_window_seconds == 0:
                return self._flush_pending_locked()
            self._cond.notify_all()
            return True

    def _watch_loop(self) -> None:
        while True:
            with self._cond:
                if self._closed or not self._subscribed:
                    return
                now = time.monotonic()
                flush_at = (self._pending_since + self._config.coalesce_window_seconds) if (self._pending_changes and self._pending_since is not None) else None
                if flush_at is not None and now >= flush_at:
                    self._flush_pending_locked()
                    flush_at, now = None, time.monotonic()
                self._cond.wait(timeout=None if flush_at is None else flush_at - now)

    def _list_loop(self, read: Callable[[], object]) -> None:
        """A due time, a stale source and what another client or process changed show within one read."""
        while True:
            next_read_at = time.monotonic() + self._config.list_read_seconds
            with self._cond:
                while (wait_s := next_read_at - time.monotonic()) > 0:
                    if self._closed or not self._subscribed:
                        return
                    self._cond.wait(timeout=wait_s)
                if self._closed or not self._subscribed:
                    return
            read()

    def _read_plugins(self, plugins: PluginsUIController) -> None:
        try:
            plugins.look_again()
        except CHANGE_ERRORS as error:
            self.plugin_errors += 1
            self.last_error = error

    def _read_automations(self, automations: TemperSessionController) -> None:
        try:
            automations.projection(emit_if_changed=True)
        except READ_ERRORS as error:
            self.automation_errors += 1
            self.last_error = error
            return
        self.automation_reads += 1
