"""Bounded subprocess execution for read-only fixture entrypoints."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pickle import PicklingError
from socket import socket, socketpair
from threading import Event, Lock
from time import monotonic
from typing import Generic, TypeVar, cast
from uuid import uuid4

from .callback_wire import (
    MAX_RESULT_BYTES,
    CallbackRequest,
    CallbackWireError,
    decode_result,
    encode_result,
)
from .contracts import ContractError, Refusal, RefusalCode
from .surfaces import ContextSnapshot, RenderedView
from .worker_memory import MAX_WORKER_RESIDENT_BYTES, resident_bytes

T = TypeVar("T")
Outcome = TypeVar("Outcome", ContextSnapshot, RenderedView)

_WORKERS = 4
_PER_PLUGIN_WORKERS = 2
_MAX_CALLBACK_SECONDS = 5
_TERMINATION_SECONDS = 1
_CANCEL_CHECK_SECONDS = 0.025
_MP = get_context("spawn")


def _run_child(
    writer: socket,
    callback: Callable[[], Outcome],
    request: CallbackRequest,
) -> None:
    with writer:
        try:
            result: ContextSnapshot | RenderedView | Refusal = callback()
        except ContractError as error:
            result = error.refusal
        except Exception as error:  # noqa: BLE001 - isolated plugin callback boundary
            result = Refusal(
                RefusalCode.CALLBACK_FAILED,
                request.plugin,
                request.subject,
                f"callback raised {type(error).__name__}",
            )
        try:
            encoded = encode_result(request, result)
        except CallbackWireError as error:
            encoded = encode_result(
                request,
                Refusal(
                    RefusalCode.OUTPUT_INVALID,
                    request.plugin,
                    request.subject,
                    str(error),
                ),
            )
        writer.sendall(encoded)


@dataclass(frozen=True, slots=True)
class CallbackState(Generic[T]):
    """Latest completed output and whether a bounded refresh is running."""

    latest: T | Refusal | None
    pending: bool
    refresh_refusal: Refusal | None = None


class _ReapFailed(RuntimeError):
    pass


class CallbackWorkers:
    """Per-registry executor with no unbounded submit queue."""

    def __init__(self, timeout_s: float) -> None:
        if not 0 < timeout_s <= _MAX_CALLBACK_SECONDS:
            raise ValueError(f"callback timeout must be in (0, {_MAX_CALLBACK_SECONDS}] seconds")
        self._timeout_s = timeout_s
        self._executor = ThreadPoolExecutor(
            max_workers=_WORKERS, thread_name_prefix="plugin-callback"
        )
        self._lock = Lock()
        self._active: dict[str, int] = {}
        self._closed = False

    def submit(
        self,
        plugin: str,
        subject: str,
        callback: Callable[[], Outcome],
        cancelled: Event,
        *,
        result_type: type[Outcome],
        source_ids: tuple[str, ...] = (),
    ) -> Future[Outcome | Refusal] | Refusal:
        with self._lock:
            plugin_workers = self._active.get(plugin, 0)
            if (
                self._closed
                or plugin_workers >= _PER_PLUGIN_WORKERS
                or sum(self._active.values()) >= _WORKERS
            ):
                return Refusal(
                    RefusalCode.CALLBACK_BUSY,
                    plugin,
                    subject,
                    "fixture callback capacity unavailable",
                    expected=_WORKERS,
                )
            self._active[plugin] = plugin_workers + 1
            request = CallbackRequest(uuid4().hex, plugin, subject, result_type, source_ids)
            future = self._executor.submit(self._run_guarded, request, callback, cancelled)
        future.add_done_callback(lambda result: self._release(plugin, result.result()))
        return future

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True)

    def _release(self, plugin: str, outcome: object) -> None:
        if isinstance(outcome, Refusal) and outcome.code is RefusalCode.CALLBACK_REAP_FAILED:
            # Quarantine this capacity until registry teardown. The process may remain live.
            return
        with self._lock:
            remaining = self._active[plugin] - 1
            if remaining == 0:
                del self._active[plugin]
            else:
                self._active[plugin] = remaining

    def _run_guarded(
        self,
        request: CallbackRequest,
        callback: Callable[[], Outcome],
        cancelled: Event,
    ) -> Outcome | Refusal:
        plugin, subject = request.plugin, request.subject
        try:
            return self._run(request, callback, cancelled)
        except _ReapFailed as error:
            return Refusal(RefusalCode.CALLBACK_REAP_FAILED, plugin, subject, str(error))
        except (OSError, ValueError, IndexError) as error:
            return Refusal(
                RefusalCode.CALLBACK_FAILED,
                plugin,
                subject,
                f"callback supervision failed: {type(error).__name__}",
            )

    def _run(
        self,
        request: CallbackRequest,
        callback: Callable[[], Outcome],
        cancelled: Event,
    ) -> Outcome | Refusal:
        plugin, subject = request.plugin, request.subject
        deadline = monotonic() + self._timeout_s
        reader, writer = socketpair()
        child = _MP.Process(
            target=_run_child,
            args=(writer, callback, request),
            daemon=True,
        )
        started = False
        try:
            if cancelled.is_set():
                return Refusal(
                    RefusalCode.CALLBACK_CANCELLED,
                    plugin,
                    subject,
                    "callback cancelled",
                )
            try:
                child.start()
                started = True
            except (OSError, TypeError, AttributeError, PicklingError) as error:
                return Refusal(
                    RefusalCode.CALLBACK_FAILED,
                    plugin,
                    subject,
                    f"callback could not start: {type(error).__name__}",
                )
            finally:
                writer.close()
            data = bytearray()
            while not cancelled.is_set():
                left = deadline - monotonic()
                if left <= 0:
                    return Refusal(
                        RefusalCode.CALLBACK_TIMEOUT,
                        plugin,
                        subject,
                        "read-only callback exceeded its deadline",
                        expected=round(self._timeout_s * 1000),
                    )
                assert child.pid is not None
                measured = resident_bytes(child.pid)
                if measured is None and child.is_alive():
                    return Refusal(
                        RefusalCode.CALLBACK_FAILED,
                        plugin,
                        subject,
                        "callback memory accounting unavailable",
                    )
                if measured is not None and measured > MAX_WORKER_RESIDENT_BYTES:
                    return Refusal(
                        RefusalCode.CALLBACK_BUDGET,
                        plugin,
                        subject,
                        "callback resident memory exceeds its budget",
                        expected=MAX_WORKER_RESIDENT_BYTES,
                        actual=measured,
                    )
                reader.settimeout(min(left, _CANCEL_CHECK_SECONDS))
                try:
                    chunk = reader.recv(65536)
                except TimeoutError:
                    continue
                except OSError as error:
                    return Refusal(
                        RefusalCode.CALLBACK_FAILED,
                        plugin,
                        subject,
                        f"callback result transport failed: {type(error).__name__}",
                    )
                if not chunk:
                    if not data:
                        return Refusal(
                            RefusalCode.CALLBACK_FAILED,
                            plugin,
                            subject,
                            "callback exited without a result",
                        )
                    try:
                        result = decode_result(request, data)
                        return cast(Outcome | Refusal, result)
                    except CallbackWireError as error:
                        return Refusal(
                            RefusalCode.OUTPUT_INVALID,
                            plugin,
                            subject,
                            str(error),
                        )
                data.extend(chunk)
                if len(data) > MAX_RESULT_BYTES:
                    return Refusal(
                        RefusalCode.OUTPUT_INVALID,
                        plugin,
                        subject,
                        "callback exceeded its result byte budget",
                        expected=MAX_RESULT_BYTES,
                    )
            return Refusal(RefusalCode.CALLBACK_CANCELLED, plugin, subject, "callback cancelled")
        finally:
            reader.close()
            writer.close()
            if started:
                if child.is_alive():
                    try:
                        child.kill()
                    except ProcessLookupError:
                        child.join(0)
                    except OSError as error:
                        raise _ReapFailed(
                            f"callback process {child.pid} could not be terminated"
                        ) from error
                child.join(_TERMINATION_SECONDS)
                if child.is_alive():
                    raise _ReapFailed(f"callback process {child.pid} could not be reaped")
            child.close()


class CallbackCache(Generic[T]):
    """Retain one completed revision and one in-flight request for a surface."""

    def __init__(self) -> None:
        self._key: object = None
        self._latest: T | Refusal | None = None
        self._future: Future[T | Refusal] | None = None
        self._cancelled = Event()

    def refresh(
        self,
        key: object,
        submit: Callable[[Event], Future[T | Refusal] | Refusal],
    ) -> CallbackState[T]:
        self.collect()
        if self._future is None and self._key != key:
            future = submit(self._cancelled)
            if isinstance(future, Refusal):
                # Capacity may become available; preserve the last real result.
                latest = self._latest if self._latest is not None else future
                return CallbackState(latest, pending=False, refresh_refusal=future)
            self._key = key
            self._future = future
        return CallbackState(self._latest, pending=self._future is not None)

    def collect(self, *, wait: bool = False) -> T | Refusal | None:
        if self._future is not None and (wait or self._future.done()):
            self._latest = self._future.result()
            self._future = None
        return self._latest

    def cancel(self) -> None:
        self._cancelled.set()
