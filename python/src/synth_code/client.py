"""Local protocol transport and read-only inspection for SYN-6245."""

from collections import deque
from pathlib import Path
from threading import Condition, Lock, Thread
from threading import Event as StopSignal

from .edition import Edition, edition_from_initialize
from .history_generated import DurableEvent, HistorySnapshot
from .history_wire import message_text, read_event, read_history
from .limits import LIMITS
from .playbook_history import PlaybookHistory, read_playbook_history
from .protocol import Event
from .transport import CommandCapacity, Connection


class Rejected(ValueError):
    def __init__(self, message, *, refusal=None, fault=None):
        super().__init__(message)
        self.refusal = refusal
        self.fault = fault


class Client:
    _transport: Connection | None = None

    def __init__(self, state: Path, run: str, version: int = 2, viewer=None):
        self.viewer = viewer
        self.state = state.absolute()
        self.run = run
        self.version = version
        self._lock = Lock()
        self._transport = None
        self._closed = False
        self._subscription = None
        self.edition = Edition.BETA
        self.terminal_policy = None
        self.capabilities = frozenset()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        if self._transport is not None:
            self._transport.close()

    def close(self):
        with self._lock:
            self._closed = True
            subscription, transport = self._subscription, self._transport
            self._transport = None
        if transport is not None:
            transport.close()
        if subscription is not None:
            subscription.close()

    def page(self, after: int) -> list[Event]:
        events = self.send("events", after=after, limit=LIMITS.client_event_page_rows)["events"]
        if self.viewer is None:
            for event in events:
                read_event(event, self.run)
        return events

    def event(self, sequence: int) -> DurableEvent:
        if type(sequence) is not int or sequence < 1:
            raise ValueError("Invalid event sequence")
        records = self.send("events", after=sequence - 1, limit=1)["events"]
        if not records or records[0]["seq"] != sequence:
            raise ValueError(f"Unknown event #{sequence}")
        return read_event(records[0], self.run)

    def snapshot(self, *, at: int | None = None, before: int | None = None) -> HistorySnapshot:
        _, history = self._snapshot(at=at, before=before)
        return history

    def playbook(self, agent: str) -> PlaybookHistory:
        """The ``agent.playbook`` revisions of side agent ``agent``, oldest first."""
        if not isinstance(agent, str) or not agent:
            raise ValueError("Playbook read requires an agent name")
        return read_playbook_history(self.send("playbook", agent=agent))

    def _connection(self):
        with self._lock:
            if self._closed:
                raise ConnectionError("Local engine client closed")
            if self._transport is None or self._transport.closed:
                name = "view.sock" if self.viewer is not None else "agent.sock"
                transport = Connection(self.state / name, self.run, self.viewer, self.version)
                try:
                    metadata = _result(
                        transport.request(
                            "initialize",
                            {
                                "client_version": "0.0.4",
                                "capabilities": [
                                    "subscribe",
                                    "live_frames",
                                    "multiplexed_commands",
                                ],
                            },
                            timeout=LIMITS.client_hello_timeout_seconds,
                        )
                    )
                    if (
                        not isinstance(metadata, dict)
                        or metadata.get("schema") != 2
                        or not isinstance(metadata.get("capabilities"), list)
                        or "subscribe" not in metadata["capabilities"]
                    ):
                        raise ConnectionError("Local engine does not support v2 subscriptions")
                    self.edition = edition_from_initialize(metadata)
                    self.capabilities = frozenset(metadata["capabilities"])
                    limits = metadata.get("limits")
                    limit = limits.get("in_flight") if isinstance(limits, dict) else None
                    if type(limit) is int and limit > 0:
                        transport.pending_limit = min(transport.pending_limit, limit)
                except (OSError, ValueError):
                    transport.close()
                    raise
                self._transport = transport
            return self._transport

    def send(self, op, **fields):
        timeout = {"turn": 910, "execute": 55}.get(op, 12)
        connection = self._connection()
        if op == "source.register" and "agent_ui_views" not in self.capabilities:
            fields.pop("views", None)
        try:
            return _result(connection.request(op, fields, timeout))
        except CommandCapacity as error:
            limit = connection.pending_limit
            raise Rejected(
                str(error),
                refusal={
                    "code": "invalid_request",
                    "stage": "request",
                    "retryable": True,
                    "failed_check": "in_flight_commands_lt",
                    "expected": limit,
                    "actual": limit,
                    "ids": {"run": self.run},
                },
            ) from error

    def subscribe(self, after=0, *, wake=lambda: None, with_history=False, source=None):
        if source is not None and (
            with_history
            or not isinstance(source, tuple)
            or len(source) != 2
            or any(not isinstance(identity, str) or not identity for identity in source)
        ):
            raise ValueError("Scoped subscription requires a source and view identity")
        with self._lock:
            if self._closed:
                raise ConnectionError("Local engine client closed")
            if self._subscription is not None:
                raise ValueError("This client already has an active subscription")
            self._subscription = Subscription(
                self, after, wake, with_history=with_history, source=source
            )
            return self._subscription

    def _snapshot(self, *, at, before):
        fields = {}
        if at is not None:
            fields["at"] = at
        if before is not None:
            fields["before"] = before
        snapshot = self.send("snapshot", **fields)
        if not isinstance(snapshot, dict):
            raise ConnectionError("Invalid snapshot from the local engine")
        return snapshot, read_history(snapshot.get("history"), self.run, at=at, before=before)

    def history_page(self, *, at=None, before=None):
        snapshot, history = self._snapshot(at=at, before=before)
        resolved: dict[tuple[str, int], str] = {}
        rows = [self._hydrate_event(event, resolved) for event in history["rows"]]
        transcript = [self._hydrate_block(block, resolved) for block in history["transcript"]]
        state = {
            "profile": snapshot.get("profile"),
            "side_activity": snapshot.get("side_activity"),
            "open_tool_clocks": snapshot.get("open_tool_clocks"),
            "model_targets": snapshot.get("model_targets", ()),
            "workflow_event": snapshot.get("workflow_event"),
            "view_state": snapshot.get("view_state"),
            "agent_ui": snapshot.get("agent_ui"),
            "sources": snapshot.get("sources", ()),
            "tool_pins": snapshot.get("tool_pins", ()),
        }
        return {**history, "rows": rows, "transcript": transcript}, state

    def _hydrate_event(self, event, resolved=None):
        if resolved is None:
            resolved = {}
        change = event.get("history_change")
        block = change["upsert"] if change else None
        if block is not None:
            # The upsert carries the canonical display row, including its original anchor.
            block = self._hydrate_block(block, resolved)
            event = {**event, "history_change": {**change, "upsert": block}}
        if event["kind"] not in {"message.completed", "reasoning.summary"}:
            return event
        payload = event["payload"]
        if payload.get("text_ref") is None or isinstance(payload.get("text"), str):
            return event
        if block is not None and "text" in block:
            text = block["text"]
        else:
            text = self._history_text(payload, resolved)
        return {**event, "payload": {**payload, "text": text}}

    def _hydrate_block(self, block, resolved):
        if block["kind"] in {"message", "reasoning"} and block.get("text_ref") is not None:
            return {**block, "text": self._history_text(block, resolved)}
        return block

    def _history_text(self, body, resolved):
        reference = body["text_ref"]
        key = reference["sha256"], reference["bytes"]
        if key not in resolved:
            resolved[key] = message_text(self, body)
        return resolved[key]


def _result(reply):
    if reply.get("ok") is False:
        raise _rejection(reply)
    if reply.get("ok") is not True:
        raise ConnectionError("Invalid reply from the local engine")
    if "result" not in reply:
        raise ConnectionError("Incomplete reply from the local engine")
    return reply["result"]


def _rejection(frame):
    refusal, fault = frame.get("refusal"), frame.get("fault")
    error = frame.get("error")
    if not isinstance(error, str):
        detail = refusal or fault or error
        error = detail.get("code") if isinstance(detail, dict) else frame.get("code")
        if not isinstance(error, str):
            error = "Local engine refused request"
    return Rejected(error, refusal=refusal, fault=fault)


SUBSCRIPTION_BATCH = LIMITS.client_subscription_batch_events


class Subscription:
    """Queue ordered push frames and resume from the last queued durable row."""

    def __init__(self, client, after, wake, *, with_history=False, source=None):
        if type(after) is not int or after < 0:
            raise ValueError("Invalid subscription cursor")
        self._client = client
        self._cursor = after
        self._source = source
        self._with_history = with_history
        self._seed_history = with_history
        self._wake = wake
        self._condition = Condition()
        self._queue = deque()
        self._stopped = StopSignal()
        self._worker = Thread(target=self._follow, daemon=True, name="synth-subscription")
        self._worker.start()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._condition:
            self._stopped.set()
            self._queue.clear()
            self._condition.notify_all()
        # Closing this socket also releases a server-side replay that is blocked
        # on our consumer. A subsequent command opens a fresh connection.
        with self._client._lock:
            if self._client._subscription is self:
                self._client._subscription = None
                if self._client._transport is not None:
                    self._client._transport.close()

    def drain(self):
        with self._condition:
            batch = list(self._queue)
            self._queue.clear()
            self._condition.notify_all()
            return batch

    def __iter__(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._stopped.is_set())
                if not self._queue:
                    return
                frame = self._queue.popleft()
                self._condition.notify_all()
            yield frame
            if frame["type"] == "refused":
                return

    def _publish(self, frame):
        with self._condition:
            self._condition.wait_for(
                lambda: self._stopped.is_set() or len(self._queue) < SUBSCRIPTION_BATCH
            )
            if self._stopped.is_set():
                return False
            self._queue.append(frame)
            self._condition.notify_all()
        self._wake()
        return True

    def _follow(self):
        delay = 0.1
        while not self._stopped.is_set():
            transport = None
            try:
                transport = self._client._connection()
                if self._stopped.is_set():
                    transport.close()
                    return
                if self._seed_history:
                    history, state = self._client.history_page()
                    if history["cursor"] < self._cursor:
                        raise ConnectionError(f"Transcript snapshot precedes #{self._cursor}")
                    if not self._publish({"type": "history", "history": history, "state": state}):
                        return
                    self._cursor = history["cursor"]
                    self._seed_history = False
                if self._source is None:
                    fields = {"after": self._cursor}
                    if self._client.terminal_policy is not None and "agent_ui" in self._client.capabilities:
                        fields["agent_ui"] = self._client.terminal_policy
                    _result(transport.request("subscribe", fields, timeout=LIMITS.client_subscribe_timeout_seconds))
                else:
                    source, view = self._source
                    _result(
                        transport.request(
                            "source.subscribe",
                            {"after": self._cursor, "source": source, "view_id": view},
                            timeout=LIMITS.client_subscribe_timeout_seconds,
                        )
                    )
                while frame := transport.next_push(self._stopped):
                    kind = frame["type"]
                    if kind == "refused":
                        raise _rejection(frame)
                    if kind == "lagged":
                        resync_from = frame.get("resync_from")
                        gap_after = (
                            resync_from
                            if type(resync_from) is int and resync_from >= 0
                            else self._cursor
                        )
                        if not self._publish({"type": "resyncing", "gap_after": gap_after}):
                            return
                        break
                    if kind == "event":
                        event = self._event(frame)
                        if self._with_history:
                            frame = {**frame, "event": self._client._hydrate_event(event)}
                    if kind == "caught_up" and frame.get("seq") != self._cursor:
                        raise ConnectionError(f"Inconsistent catch-up cursor after #{self._cursor}")
                    if kind == "live":
                        body = frame.get("frame")
                        if not isinstance(body, dict):
                            raise ConnectionError("Invalid live frame from the local engine")
                        if self._source is not None and (
                            body.get("kind") != "view.changed"
                            and (
                                body.get("kind") not in {"source.frame", "source.health"}
                                or body.get("source") != self._source[0]
                            )
                        ):
                            raise ConnectionError(
                                "Live frame exceeded its authenticated source scope"
                            )
                    if not self._publish(frame):
                        return
                    if kind == "event":
                        self._cursor = event["seq"]
                    if kind in {"event", "caught_up"}:
                        delay = 0.1
            except Rejected as error:
                if transport is not None:
                    transport.close()
                detail = error.refusal or error.fault or {}
                if detail.get("retryable") is not True:
                    self._publish({"type": "refused", "error": error})
                    return
                delay = self._backoff(error, delay)
            except CommandCapacity as error:
                delay = self._backoff(error, delay)
            except (OSError, ValueError) as error:
                if transport is not None:
                    transport.close()
                delay = self._backoff(error, delay)

    def _backoff(self, error, delay):
        if self._publish({"type": "disconnected", "error": error}):
            with self._condition:
                self._condition.wait_for(self._stopped.is_set, timeout=delay)
        return min(delay * 2, LIMITS.client_reconnect_backoff_max_seconds)

    def _valid_cursor(self, sequence: int) -> bool:
        if self._source is not None:
            return sequence > self._cursor
        return sequence == self._cursor + 1

    def _event(self, frame) -> Event:
        event = frame.get("event")
        if (
            not isinstance(event, dict)
            or event.get("run") != self._client.run
            or type(event.get("seq")) is not int
            or not self._valid_cursor(event["seq"])
            or not isinstance(event.get("kind"), str)
            or not isinstance(event.get("payload"), dict)
        ):
            raise ConnectionError(f"Discontinuous or invalid journal after #{self._cursor}")
        if self._source is not None and (
            event["kind"] not in {"source.registered", "source.fact"}
            or event["payload"].get("source") != self._source[0]
        ):
            raise ConnectionError("Source subscription exceeded its authenticated scope")
        return event


def bound_workspace(client: Client) -> Path:
    """Resolve the journal's workspace through the owning daemon."""
    return Path(client.send("describe")["target"])
