"""Asynchronous tool call coordinator with durable reconnect and serialization (SUB-630).

Executes independent read-only direct function/custom tool calls concurrently
with persisted ``call_id``, ``deadline_at``, and ``result`` across reconnect.
Delivers out-of-order completions exactly once, strictly serializes mutating/write
tools, excludes hosted and programmatic tools from async registration, and disables
parallel tool calls in provider multi-agent async mode.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

__all__ = [
    "AsyncCallStatus",
    "AsyncToolCallRequest",
    "AsyncToolCoordinator",
    "AsyncToolDelivery",
    "AsyncToolError",
    "AsyncToolRecord",
    "AsyncToolRegistrationError",
    "AsyncToolRouteCapabilities",
    "AsyncToolRouteError",
    "AsyncToolSpec",
    "AsyncToolStateStore",
    "ProviderExecutionMode",
    "ToolExecutionCategory",
    "ToolMutationClass",
]

_EXCLUDED_CATEGORIES: frozenset[ToolExecutionCategory]


class ToolExecutionCategory(StrEnum):
    """Tool execution categories governing async registration eligibility."""

    DIRECT_FUNCTION = "direct_function"
    DIRECT_CUSTOM = "direct_custom"
    HOSTED = "hosted"
    PROGRAMMATIC = "programmatic"


_EXCLUDED_CATEGORIES = frozenset(
    {ToolExecutionCategory.HOSTED, ToolExecutionCategory.PROGRAMMATIC}
)


class ToolMutationClass(StrEnum):
    """Whether a direct tool call is read-only or mutating."""

    READ_ONLY = "read_only"
    MUTATING = "mutating"


class ProviderExecutionMode(StrEnum):
    """Provider execution mode affecting whether parallel tool calls are allowed."""

    SINGLE_AGENT = "single_agent"
    PROVIDER_MULTI_AGENT_ASYNC = "provider_multi_agent_async"


class AsyncCallStatus(StrEnum):
    """Durable lifecycle state of an async tool call."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class AsyncToolError(RuntimeError):
    """Typed base error for async tool coordination failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class AsyncToolRegistrationError(AsyncToolError):
    """Raised when a tool cannot be registered for async execution."""

    def __init__(self, code: str, tool_name: str, detail: str) -> None:
        super().__init__(code, f"Tool {tool_name!r}: {detail}")
        self.tool_name = tool_name


class AsyncToolRouteError(AsyncToolError):
    """Raised when the active model/transport route is not verified for async tools."""

    def __init__(self, model_id: str, transport: str, detail: str) -> None:
        super().__init__(
            "async_tools_route_unverified",
            f"Async tool calling refused on model={model_id!r}, transport={transport!r}: {detail}",
        )
        self.model_id = model_id
        self.transport = transport


def _require_non_empty(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AsyncToolError("invalid_identifier", f"{name} must be a non-empty string")
    return value


@dataclass(frozen=True, slots=True)
class AsyncToolRouteCapabilities:
    """Verified route and execution-mode policy for async tool dispatch."""

    model_id: str
    transport: str
    async_tools_verified: bool
    provider_mode: ProviderExecutionMode = ProviderExecutionMode.SINGLE_AGENT
    max_concurrent_reads: int = 8

    def __post_init__(self) -> None:
        _require_non_empty("model_id", self.model_id)
        _require_non_empty("transport", self.transport)
        if self.max_concurrent_reads <= 0:
            raise AsyncToolError("invalid_concurrency", "max_concurrent_reads must be positive")

    @property
    def parallel_tool_calls_enabled(self) -> bool:
        """Disable parallel calls in provider multi-agent async mode."""
        if self.provider_mode == ProviderExecutionMode.PROVIDER_MULTI_AGENT_ASYNC:
            return False
        return self.async_tools_verified

    @property
    def effective_read_concurrency(self) -> int:
        if not self.parallel_tool_calls_enabled:
            return 1
        return self.max_concurrent_reads

    def wire_tool_config(self) -> dict[str, Any]:
        """Wire configuration explicitly disabling parallel tool calls in multi-agent async mode."""
        return {
            "parallel_tool_calls": self.parallel_tool_calls_enabled,
            "provider_mode": str(self.provider_mode),
        }


@dataclass(frozen=True, slots=True)
class AsyncToolSpec:
    """Registered tool descriptor for ``AsyncToolCoordinator``."""

    name: str
    category: ToolExecutionCategory
    mutation_class: ToolMutationClass
    handler: Callable[[Mapping[str, Any]], Awaitable[Any] | Any]
    default_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        _require_non_empty("name", self.name)
        if self.default_timeout_seconds <= 0:
            raise AsyncToolError(
                "invalid_timeout", f"default_timeout_seconds for {self.name!r} must be positive"
            )


@dataclass(frozen=True, slots=True)
class AsyncToolCallRequest:
    """One submitted tool call with explicit caller-bound ``call_id`` and deadline."""

    call_id: str
    tool_name: str
    arguments: Mapping[str, Any]
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        _require_non_empty("call_id", self.call_id)
        _require_non_empty("tool_name", self.tool_name)
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise AsyncToolError("invalid_timeout", "timeout_seconds must be positive")


@dataclass(frozen=True, slots=True)
class AsyncToolRecord:
    """Durable record persisted across disconnect/reconnect for each tool call."""

    call_id: str
    tool_name: str
    category: ToolExecutionCategory
    mutation_class: ToolMutationClass
    status: AsyncCallStatus
    registered_at: float
    deadline_at: float
    completed_at: float | None = None
    completion_seq: int | None = None
    result: Any = None
    error_code: str | None = None
    error_message: str | None = None
    delivered: bool = False
    delivery_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool_name": self.tool_name,
            "category": str(self.category),
            "mutation_class": str(self.mutation_class),
            "status": str(self.status),
            "registered_at": self.registered_at,
            "deadline_at": self.deadline_at,
            "completed_at": self.completed_at,
            "completion_seq": self.completion_seq,
            "result": self.result,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "delivered": self.delivered,
            "delivery_count": self.delivery_count,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> AsyncToolRecord:
        return cls(
            call_id=str(payload["call_id"]),
            tool_name=str(payload["tool_name"]),
            category=ToolExecutionCategory(str(payload["category"])),
            mutation_class=ToolMutationClass(str(payload["mutation_class"])),
            status=AsyncCallStatus(str(payload["status"])),
            registered_at=float(payload["registered_at"]),
            deadline_at=float(payload["deadline_at"]),
            completed_at=(
                None if payload.get("completed_at") is None else float(payload["completed_at"])
            ),
            completion_seq=(
                None if payload.get("completion_seq") is None else int(payload["completion_seq"])
            ),
            result=payload.get("result"),
            error_code=(
                None if payload.get("error_code") is None else str(payload["error_code"])
            ),
            error_message=(
                None if payload.get("error_message") is None else str(payload["error_message"])
            ),
            delivered=bool(payload.get("delivered", False)),
            delivery_count=int(payload.get("delivery_count", 0)),
        )


@dataclass(frozen=True, slots=True)
class AsyncToolDelivery:
    """Exactly-once delivery envelope emitted when a call finishes or times out."""

    call_id: str
    tool_name: str
    status: AsyncCallStatus
    result: Any
    error_code: str | None
    error_message: str | None
    completed_at: float | None
    completion_seq: int | None


class AsyncToolStateStore:
    """Durable store persisting ``call_id``, ``deadline_at``, and results across reconnect."""

    def __init__(self, state_path: Path | None = None) -> None:
        self._state_path = state_path
        self._records: dict[str, AsyncToolRecord] = {}
        self._completion_seq: int = 0
        if state_path is not None and state_path.exists():
            self._load()

    def next_completion_seq(self) -> int:
        self._completion_seq += 1
        return self._completion_seq

    def put(self, record: AsyncToolRecord) -> None:
        self._records[record.call_id] = record
        self._flush()

    def get(self, call_id: str) -> AsyncToolRecord | None:
        return self._records.get(call_id)

    def all_records(self) -> tuple[AsyncToolRecord, ...]:
        return tuple(self._records.values())

    def reload_from_disk(self) -> None:
        if self._state_path is not None and self._state_path.exists():
            self._load()

    def _flush(self) -> None:
        if self._state_path is None:
            return
        payload = {
            "completion_seq": self._completion_seq,
            "records": [rec.to_dict() for rec in self._records.values()],
        }
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._state_path.parent, prefix=".async-tools-", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._state_path)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)
            raise

    def _load(self) -> None:
        assert self._state_path is not None
        raw = self._state_path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        self._completion_seq = int(data.get("completion_seq", 0))
        self._records = {}
        for item in data.get("records", ()):
            rec = AsyncToolRecord.from_dict(item)
            self._records[rec.call_id] = rec


_TERMINAL_STATUSES: frozenset[AsyncCallStatus] = frozenset(
    {
        AsyncCallStatus.COMPLETED,
        AsyncCallStatus.FAILED,
        AsyncCallStatus.TIMED_OUT,
        AsyncCallStatus.CANCELLED,
    }
)


class AsyncToolCoordinator:
    """Coordinates concurrent read-only direct calls, serialized writes, and reconnect delivery."""

    def __init__(
        self,
        route: AsyncToolRouteCapabilities,
        *,
        store: AsyncToolStateStore | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._route = route
        self._store = store if store is not None else AsyncToolStateStore()
        self._clock = clock
        self._tools: dict[str, AsyncToolSpec] = {}
        self._active_tasks: dict[str, asyncio.Task[AsyncToolRecord]] = {}
        self._delivery_queue: asyncio.Queue[AsyncToolDelivery] = asyncio.Queue()

    @property
    def route(self) -> AsyncToolRouteCapabilities:
        return self._route

    @property
    def store(self) -> AsyncToolStateStore:
        return self._store

    def register_tool(self, spec: AsyncToolSpec) -> None:
        """Register a direct tool; strictly excludes hosted and programmatic tools."""
        if spec.category in _EXCLUDED_CATEGORIES:
            raise AsyncToolRegistrationError(
                "excluded_tool_category",
                spec.name,
                f"Category {spec.category!r} is excluded from async tool registration",
            )
        if spec.name in self._tools:
            raise AsyncToolRegistrationError(
                "duplicate_tool_registration",
                spec.name,
                "Tool is already registered",
            )
        self._tools[spec.name] = spec

    def registered_tool_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools.keys()))

    def wire_tool_config(self) -> dict[str, Any]:
        return self._route.wire_tool_config()

    async def execute_batch(
        self,
        requests: Sequence[AsyncToolCallRequest],
        *,
        on_delivery: Callable[[AsyncToolDelivery], Awaitable[None] | None] | None = None,
    ) -> tuple[AsyncToolDelivery, ...]:
        """Execute a batch: concurrent read-only direct calls, strictly serialized writes.

        Returns deliveries in actual completion order (including out-of-order completions),
        delivering each ``call_id`` exactly once.
        """
        if not self._route.async_tools_verified:
            raise AsyncToolRouteError(
                self._route.model_id,
                self._route.transport,
                "route must be verified before async tool execution",
            )

        specs_and_reqs: list[tuple[AsyncToolSpec, AsyncToolCallRequest]] = []
        seen_ids: set[str] = set()
        for req in requests:
            if req.call_id in seen_ids:
                raise AsyncToolError(
                    "duplicate_call_id", f"Duplicate call_id {req.call_id!r} in batch"
                )
            seen_ids.add(req.call_id)
            spec = self._tools.get(req.tool_name)
            if spec is None:
                raise AsyncToolRegistrationError(
                    "unregistered_tool",
                    req.tool_name,
                    "Tool is not registered with AsyncToolCoordinator",
                )
            specs_and_reqs.append((spec, req))

        deliveries: list[AsyncToolDelivery] = []

        async def _emit_once(call_id: str) -> None:
            delivery = self.consume_delivery(call_id)
            if delivery is None:
                return
            deliveries.append(delivery)
            await self._delivery_queue.put(delivery)
            if on_delivery is not None:
                maybe = on_delivery(delivery)
                if inspect.isawaitable(maybe):
                    await maybe

        # Partition into contiguous read-only waves separated by strictly serialized writes.
        # In PROVIDER_MULTI_AGENT_ASYNC mode, parallel calls are disabled so every call runs serially.
        allow_parallel = self._route.parallel_tool_calls_enabled
        read_sem = asyncio.Semaphore(self._route.effective_read_concurrency)
        pending_reads: list[tuple[AsyncToolSpec, AsyncToolCallRequest]] = []

        async def _flush_reads() -> None:
            if not pending_reads:
                return
            wave = list(pending_reads)
            pending_reads.clear()
            if not allow_parallel or len(wave) == 1:
                for spec, req in wave:
                    await self._run_single(spec, req, read_sem)
                    await _emit_once(req.call_id)
                return

            tasks: list[asyncio.Task[AsyncToolRecord]] = []
            for spec, req in wave:
                task = asyncio.create_task(
                    self._run_single(spec, req, read_sem),
                    name=f"async-tool-{req.call_id}",
                )
                self._active_tasks[req.call_id] = task
                tasks.append(task)
            try:
                for completed_fut in asyncio.as_completed(tasks):
                    rec = await completed_fut
                    await _emit_once(rec.call_id)
            finally:
                for _, req in wave:
                    self._active_tasks.pop(req.call_id, None)

        for spec, req in specs_and_reqs:
            if spec.mutation_class == ToolMutationClass.READ_ONLY and allow_parallel:
                pending_reads.append((spec, req))
            else:
                # Strict barrier: settle any prior reads before executing a mutating/serial call.
                await _flush_reads()
                await self._run_single(spec, req, None)
                await _emit_once(req.call_id)

        await _flush_reads()
        return tuple(deliveries)

    async def _run_single(
        self,
        spec: AsyncToolSpec,
        req: AsyncToolCallRequest,
        sem: asyncio.Semaphore | None,
    ) -> AsyncToolRecord:
        existing = self._store.get(req.call_id)
        if existing is not None and existing.status in _TERMINAL_STATUSES:
            return existing

        now = self._clock()
        timeout = (
            spec.default_timeout_seconds if req.timeout_seconds is None else req.timeout_seconds
        )
        deadline_at = now + timeout
        pending_record = AsyncToolRecord(
            call_id=req.call_id,
            tool_name=spec.name,
            category=spec.category,
            mutation_class=spec.mutation_class,
            status=AsyncCallStatus.PENDING,
            registered_at=now,
            deadline_at=deadline_at,
        )
        self._store.put(pending_record)

        async def _invoke() -> AsyncToolRecord:
            running = AsyncToolRecord(
                call_id=req.call_id,
                tool_name=spec.name,
                category=spec.category,
                mutation_class=spec.mutation_class,
                status=AsyncCallStatus.RUNNING,
                registered_at=pending_record.registered_at,
                deadline_at=deadline_at,
            )
            self._store.put(running)
            try:
                raw_result = spec.handler(dict(req.arguments))
                if inspect.isawaitable(raw_result):
                    value = await asyncio.wait_for(raw_result, timeout=timeout)
                else:
                    value = raw_result
                finished_at = self._clock()
                completed = AsyncToolRecord(
                    call_id=req.call_id,
                    tool_name=spec.name,
                    category=spec.category,
                    mutation_class=spec.mutation_class,
                    status=AsyncCallStatus.COMPLETED,
                    registered_at=pending_record.registered_at,
                    deadline_at=deadline_at,
                    completed_at=finished_at,
                    completion_seq=self._store.next_completion_seq(),
                    result=value,
                )
                self._store.put(completed)
                return completed
            except TimeoutError:
                finished_at = self._clock()
                timed_out = AsyncToolRecord(
                    call_id=req.call_id,
                    tool_name=spec.name,
                    category=spec.category,
                    mutation_class=spec.mutation_class,
                    status=AsyncCallStatus.TIMED_OUT,
                    registered_at=pending_record.registered_at,
                    deadline_at=deadline_at,
                    completed_at=finished_at,
                    completion_seq=self._store.next_completion_seq(),
                    error_code="tool_call_deadline_exceeded",
                    error_message=f"Call {req.call_id!r} exceeded {timeout:.3f}s deadline (in_doubt)",
                )
                self._store.put(timed_out)
                return timed_out
            except asyncio.CancelledError:
                finished_at = self._clock()
                cancelled = AsyncToolRecord(
                    call_id=req.call_id,
                    tool_name=spec.name,
                    category=spec.category,
                    mutation_class=spec.mutation_class,
                    status=AsyncCallStatus.CANCELLED,
                    registered_at=pending_record.registered_at,
                    deadline_at=deadline_at,
                    completed_at=finished_at,
                    completion_seq=self._store.next_completion_seq(),
                    error_code="tool_call_cancelled",
                    error_message=f"Call {req.call_id!r} was cancelled",
                )
                self._store.put(cancelled)
                raise
            except Exception as exc:
                finished_at = self._clock()
                failed = AsyncToolRecord(
                    call_id=req.call_id,
                    tool_name=spec.name,
                    category=spec.category,
                    mutation_class=spec.mutation_class,
                    status=AsyncCallStatus.FAILED,
                    registered_at=pending_record.registered_at,
                    deadline_at=deadline_at,
                    completed_at=finished_at,
                    completion_seq=self._store.next_completion_seq(),
                    error_code=type(exc).__name__,
                    error_message=str(exc),
                )
                self._store.put(failed)
                return failed

        if sem is None:
            return await _invoke()
        async with sem:
            return await _invoke()

    def record_external_completion(
        self,
        call_id: str,
        *,
        result: Any = None,
        error_code: str | None = None,
        error_message: str | None = None,
        now: float | None = None,
    ) -> AsyncToolRecord:
        """Record a completion arriving asynchronously (idempotent on duplicate frames)."""
        current = self._store.get(call_id)
        if current is None:
            raise AsyncToolError("unknown_call_id", f"Unknown async call_id {call_id!r}")
        if current.status in _TERMINAL_STATUSES:
            return current
        finished_at = self._clock() if now is None else now
        status = AsyncCallStatus.FAILED if error_code is not None else AsyncCallStatus.COMPLETED
        updated = AsyncToolRecord(
            call_id=current.call_id,
            tool_name=current.tool_name,
            category=current.category,
            mutation_class=current.mutation_class,
            status=status,
            registered_at=current.registered_at,
            deadline_at=current.deadline_at,
            completed_at=finished_at,
            completion_seq=self._store.next_completion_seq(),
            result=result,
            error_code=error_code,
            error_message=error_message,
            delivered=current.delivered,
            delivery_count=current.delivery_count,
        )
        self._store.put(updated)
        return updated

    def expire_overdue_calls(self, *, now: float | None = None) -> tuple[AsyncToolRecord, ...]:
        """Transition any persisted pending/running calls past ``deadline_at`` to TIMED_OUT."""
        current_time = self._clock() if now is None else now
        expired: list[AsyncToolRecord] = []
        for rec in self._store.all_records():
            if rec.status in (AsyncCallStatus.PENDING, AsyncCallStatus.RUNNING) and current_time >= rec.deadline_at:
                timed_out = AsyncToolRecord(
                    call_id=rec.call_id,
                    tool_name=rec.tool_name,
                    category=rec.category,
                    mutation_class=rec.mutation_class,
                    status=AsyncCallStatus.TIMED_OUT,
                    registered_at=rec.registered_at,
                    deadline_at=rec.deadline_at,
                    completed_at=current_time,
                    completion_seq=self._store.next_completion_seq(),
                    error_code="tool_call_deadline_exceeded",
                    error_message=f"Persisted call {rec.call_id!r} passed deadline across reconnect (in_doubt)",
                    delivered=rec.delivered,
                    delivery_count=rec.delivery_count,
                )
                self._store.put(timed_out)
                expired.append(timed_out)
        return tuple(expired)

    def consume_delivery(self, call_id: str) -> AsyncToolDelivery | None:
        """Atomically consume a terminal call result exactly once."""
        rec = self._store.get(call_id)
        if rec is None or rec.status not in _TERMINAL_STATUSES or rec.delivered:
            return None
        marked = AsyncToolRecord(
            call_id=rec.call_id,
            tool_name=rec.tool_name,
            category=rec.category,
            mutation_class=rec.mutation_class,
            status=rec.status,
            registered_at=rec.registered_at,
            deadline_at=rec.deadline_at,
            completed_at=rec.completed_at,
            completion_seq=rec.completion_seq,
            result=rec.result,
            error_code=rec.error_code,
            error_message=rec.error_message,
            delivered=True,
            delivery_count=rec.delivery_count + 1,
        )
        self._store.put(marked)
        return AsyncToolDelivery(
            call_id=marked.call_id,
            tool_name=marked.tool_name,
            status=marked.status,
            result=marked.result,
            error_code=marked.error_code,
            error_message=marked.error_message,
            completed_at=marked.completed_at,
            completion_seq=marked.completion_seq,
        )

    def drain_undelivered(self, *, now: float | None = None) -> tuple[AsyncToolDelivery, ...]:
        """Expire overdue persisted calls and deliver every undelivered terminal result once."""
        self.expire_overdue_calls(now=now)
        ready = [
            rec
            for rec in self._store.all_records()
            if rec.status in _TERMINAL_STATUSES and not rec.delivered
        ]
        ready.sort(
            key=lambda r: (
                r.completion_seq if r.completion_seq is not None else 0,
                r.call_id,
            )
        )
        out: list[AsyncToolDelivery] = []
        for rec in ready:
            delivery = self.consume_delivery(rec.call_id)
            if delivery is not None:
                out.append(delivery)
        return tuple(out)

    @classmethod
    def reconnect(
        cls,
        route: AsyncToolRouteCapabilities,
        *,
        state_path: Path,
        tools: Sequence[AsyncToolSpec] = (),
        clock: Callable[[], float] = time.time,
    ) -> AsyncToolCoordinator:
        """Reconnect a new coordinator against persisted ``call_id`` / deadline / result state."""
        store = AsyncToolStateStore(state_path=state_path)
        coordinator = cls(route, store=store, clock=clock)
        for spec in tools:
            coordinator.register_tool(spec)
        return coordinator
