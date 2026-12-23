"""Bounded stdio provider adapter for Shoal-served Inkling and Synth Swarms turns."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Callable
from enum import StrEnum
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from .edition import Edition, EditionUnavailable, Feature, require_feature
from .image_input import turn_image
from .limits import LIMITS
from .provider_fault import (
    Code,
    Fault,
    ProviderFault,
    exception_fault,
    retry_code,
    swarms_fault,
)
from .provider_frames import (
    AdapterBudgets,
    MessagePhase,
    ProviderFrames,
    frame,
    protocol,
    wire_bytes,
)

if TYPE_CHECKING:
    from .provider_runtime_hooks import ProviderStepRuntimeHooks
    from .step_services.adapter import ServedStep

__all__ = [
    "ProviderFault",
    "adapter",
    "infer_shoal_step",
    "main",
]

_CONTEXT_TRACE_WORKSPACE = "SYNTH_CODE_CONTEXT_TRACE_WORKSPACE"
_CONTEXT_TRACE_MARKER = "SYNTH_CODE_CONTEXT_TRACE_MARKER"
_SYNTHETIC_MARKER = re.compile(r"ATLAS-PRIVATE-[A-Z0-9_-]{1,120}")
_TRACE_RECALL_IDS_MAX = LIMITS.provider_trace_recall_ids_max

RETIRED_PROVIDERS = frozenset({"codex"})
RETIRED_PROVIDER_MESSAGE = "This run used a retired provider; start a new run."


def emit(value):
    sys.stdout.buffer.write(wire_bytes(value) + b"\n")
    sys.stdout.buffer.flush()


# The single-agent public edition offers only the view tool; Rust refuses every other agent tool.
PUBLIC_AGENT_TOOLS = frozenset({"ui_manage"})


class RequestStage(StrEnum):
    """What a request to the model is doing, as a person reads it under an agent's name (F3, the Mac rows)."""

    QUEUED = "Waiting for the model"
    DISPATCHED = "The model is working"
    RESUMING = "Reconnecting to the model"


class _StillWorking:
    """Tells the runtime that the model works while a step has nothing to show yet.

    Reasoning and the arguments of a call are not shown, and the runtime ends an adapter that stays silent for
    `adapter_timeout_seconds`. A step may think, or write one large call, for longer than that.
    """

    EVERY_SECONDS = LIMITS.provider_stream_progress_timeout_seconds / 3

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._told = clock()

    def unseen_delta(self) -> None:
        now = self._clock()
        if now - self._told >= self.EVERY_SECONDS:
            self._told = now
            emit(frame("turn.progress", label=RequestStage.DISPATCHED.value))


def _public(request) -> bool:
    """Rust stamps its compiled edition on each turn request; absent means beta."""
    return request.get("edition") == Edition.PUBLIC


def _core_status_context(request):
    context = request["context"]
    active_nodes = request.get("active_nodes")
    if isinstance(active_nodes, dict) and not _public(request):
        from .agent_panels import subagent_snapshot

        snapshot = subagent_snapshot(active_nodes)
        if snapshot:
            context += "\n\nHarness subagent status " + json.dumps(
                snapshot, ensure_ascii=False
            )
    return context


def _retrying(stream, event) -> None:
    """Frame an admission-backoff or supplier-throttle retry (`shoal.RETRYING_EVENT`) for the
    runtime: a typed, retryable rate limit or overload carrying attempt count and any backoff timing."""
    state = event.get("state")
    stage = "admission" if state == "admission_backoff" else "provider"
    raw_cause = event.get("cause")
    cause = raw_cause if isinstance(raw_cause, str) and raw_cause else event["code"]
    fields: dict[str, object] = {
        "attempt": event["attempt"],
        "fault": Fault(
            retry_code(event["code"]),
            cause,
            event.get("upstream_status"),
            retryable=True,
            stage=stage,
        ).wire(),
    }
    if isinstance(state, str) and state:
        fields["state"] = state
    retry_after = event.get("retry_after_seconds", event.get("delay_seconds"))
    if (
        isinstance(retry_after, (int, float))
        and not isinstance(retry_after, bool)
        and math.isfinite(retry_after)
        and retry_after >= 0
    ):
        fields["retry_after_seconds"] = float(retry_after)
    retry_at = event.get("retry_at")
    if isinstance(retry_at, str) and retry_at:
        fields["retry_at"] = retry_at
    stream.send("retrying", **fields)


def _bind_workspace_project_context(request: dict) -> dict:
    """Bind the daemon's active workspace when local preference or recall stores exist."""
    if any(request.get(key) is not None for key in ("project_context", "project_id", "workspace")):
        return request
    explicit = os.environ.get("SYNTH_CODE_HOME")
    if explicit and explicit.strip():
        home = Path(explicit).expanduser()
        has_store = (home / "interaction-preferences.json").is_file() or (home / "budgeted-recall.json").is_file()
    else:
        home = Path.home() / ".synth-code"
        if not os.access(home, os.R_OK | os.X_OK):
            return request
        has_store = (home / "interaction-preferences.json").is_file() or (home / "budgeted-recall.json").is_file()
    if has_store:
        return request | {"workspace": str(Path.cwd())}
    return request


def _observe_prepared_context(
    prepared: dict, hooks: ProviderStepRuntimeHooks, *, model_input_field: str
) -> None:
    """Write one metadata-only witness to the daemon's existing adapter stderr pipe."""
    trace_workspace = os.environ.get(_CONTEXT_TRACE_WORKSPACE)
    if not trace_workspace or trace_workspace != str(Path.cwd().resolve()):
        return

    wire = json.dumps(
        prepared, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False
    )
    identity = prepared.get("identity", prepared.get("request_identity"))
    step = prepared.get("step")
    preparation = hooks.last_preparation
    context = None if preparation is None else preparation.project_context
    preference = None if context is None else context.preferences["reporting_units"]
    selection = None if context is None else context.recall_selection
    entries = () if selection is None else selection.selected
    input_text = prepared.get(model_input_field)
    marker = os.environ.get(_CONTEXT_TRACE_MARKER, "")
    marker_present = None
    if _SYNTHETIC_MARKER.fullmatch(marker):
        marker_present = marker.casefold() in wire.casefold()
    key = None
    if isinstance(identity, str) and type(step) is int:
        key = hashlib.sha256(f"{identity}\x1f{step}".encode()).hexdigest()
    elif isinstance(identity, str) and model_input_field == "context":
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()

    receipt = {
        "kind": "provider.project_context.prepared",
        "version": 1,
        "provider": prepared.get("provider"),
        "role": prepared.get("role"),
        "identity": identity,
        "step": step,
        "idempotency_key": key,
        "project_id": None if context is None else context.project_id,
        "context_injected": (
            context is not None
            and isinstance(input_text, str)
            and context.rendered_block in input_text
        ),
        "reporting_units": None if preference is None else preference.value,
        "preference_source": None if preference is None else preference.source_layer.value,
        "preference_revision": None if preference is None else preference.revision,
        "recall_enabled": None if context is None else context.recall_opt_in,
        "selected_recall_count": len(entries),
        "selected_recall_id_sha256": [
            hashlib.sha256(entry.entry_id.encode("utf-8")).hexdigest()
            for entry in entries[:_TRACE_RECALL_IDS_MAX]
        ],
        "synthetic_marker_present": marker_present,
        "prepared_request_sha256": hashlib.sha256(wire.encode("utf-8")).hexdigest(),
    }
    print(json.dumps(receipt, separators=(",", ":")), file=sys.stderr, flush=True)


def infer_shoal_turn(request, infer_turn, *, runtime_hooks=None):
    from .provider_runtime_hooks import ProviderStepRuntimeHooks
    from .shoal import RETRYING_EVENT

    hooks = (
        runtime_hooks
        if runtime_hooks is not None
        else ProviderStepRuntimeHooks.from_request(request)
    )
    prepared_request = hooks.prepare_request(request)
    _observe_prepared_context(prepared_request, hooks, model_input_field="context")
    stream = ProviderFrames(emit, AdapterBudgets.resolve(prepared_request))
    turn = None

    def message_id(item, content_index):
        if (
            not isinstance(item, str)
            or type(content_index) is not int
            or content_index < 0
        ):
            raise protocol("Invalid Responses output identity")
        return f"{item}/{content_index}"

    def on_event(event):
        nonlocal turn
        if event.get("type") == RETRYING_EVENT:
            # The throttled attempt produced no output; the re-send opens a new response.
            turn = None
            _retrying(stream, event)
            return
        match event.get("type"):
            case "response.created":
                turn = event["response"]["id"]
            case "response.output_text.delta":
                stream.message_delta(
                    message_id(event["item_id"], event["content_index"]),
                    event["delta"],
                    phase=MessagePhase.FINAL,
                )

    try:
        result = infer_turn(prepared_request, on_event=on_event)
        if turn is not None and turn != result["turn"]:
            raise protocol("Responses changed the turn identity")
        turn = result["turn"]
        messages = result.pop("messages")
        for message in messages:
            stream.complete_message(
                message_id(message["item"], message["content_index"]),
                message["text"],
                phase=MessagePhase.FINAL,
            )
        messages = stream.results()
        if any(not message["stream_final"] for message in messages):
            raise ProviderFault(Code.INCOMPLETE)
        return frame("receipt", **result, messages=messages)
    except Exception as error:
        fault = ProviderFault(exception_fault(error))
        messages = stream.results()
        if messages and turn is not None:
            fault.partial_receipt = frame(
                "receipt",
                provider="inkling-2-mini",
                thread=None,
                turn=turn,
                messages=messages,
                usage=None,
                history_verified=False,
            )
        raise fault from error


def infer_shoal_step(request, infer_step, *, runtime_hooks=None, clock: Callable[[], float] = monotonic):
    """Stateless per-step handler for the version-3 `step` frame (TEMPER_TOOL_LOOP.md section 2).

    Streams message deltas, then returns the single terminal `step.receipt` frame.
    Function calls are reported, never executed; Rust owns dispatch and the journal.
    """
    from .step_services.adapter import served_step

    with served_step(request, Path.cwd(), lambda label: emit(frame("turn.progress", label=label))) as served:
        return _infer_served_step(served, infer_step, runtime_hooks=runtime_hooks, working=_StillWorking(clock))


def _infer_served_step(served: ServedStep, infer_step, *, runtime_hooks, working: _StillWorking):
    from .provider_runtime_hooks import ProviderStepRuntimeHooks
    from .shoal import RETRYING_EVENT, StepDisposition, StepInvalid

    request = served.request
    hooks = (
        runtime_hooks
        if runtime_hooks is not None
        else ProviderStepRuntimeHooks.from_request(request)
    )
    prepared_request = hooks.prepare_request(request)
    _observe_prepared_context(prepared_request, hooks, model_input_field="instructions")
    stream = ProviderFrames(emit, AdapterBudgets.resolve(prepared_request))
    turn = None
    streamed_calls: dict[str, dict[str, str]] = {}

    def message_id(item, content_index):
        if (
            not isinstance(item, str)
            or type(content_index) is not int
            or content_index < 0
        ):
            raise protocol("Invalid Responses output identity")
        return f"{item}/{content_index}"

    def streamed_call(item):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise protocol("malformed_function_call: streamed item has no id")
        return streamed_calls.setdefault(item["id"], {"arguments": ""})

    def on_event(event):
        nonlocal turn
        if event.get("type") == RETRYING_EVENT:
            # The throttled attempt produced no output or call; the re-send opens a new response.
            turn = None
            _retrying(stream, event)
            return
        match event.get("type"):
            case "response.created":
                turn = event["response"]["id"]
            case "synth_code.shoal_accepted":
                emit(frame("shoal.accepted", response_id=event["response_id"]))
            case ("synth_code.shoal_queued" | "synth_code.shoal_dispatched" | "synth_code.shoal_resuming") as reached:
                emit(frame("turn.progress", label=RequestStage[reached.rpartition("_")[2].upper()].value))
            case "response.output_text.delta" if event.get("delta") != "":
                # Inkling opens each call step with an empty text delta; reserving a message
                # for it would surface a blank assistant message. Text starts at its first byte.
                stream.message_delta(
                    message_id(event["item_id"], event["content_index"]),
                    event["delta"],
                    phase=MessagePhase.FINAL,
                )
            case "response.output_item.added" | "response.output_item.done" if (
                event.get("item", {}).get("type") == "function_call"
            ):
                call = streamed_call(event["item"])
                for field in ("call_id", "name"):
                    value = event["item"].get(field)
                    if value is not None and call.setdefault(field, value) != value:
                        raise protocol(
                            f"function_call_stream_mismatch: {field} changed"
                        )
                if event["type"] == "response.output_item.done":
                    call["done"] = event["item"].get("arguments")
            case "response.reasoning_text.delta" | "response.reasoning_summary_text.delta":
                working.unseen_delta()
            case "response.function_call_arguments.delta":
                working.unseen_delta()
                if not isinstance(event.get("delta"), str):
                    raise protocol(
                        "malformed_function_call: arguments delta is not a string"
                    )
                streamed_call({"id": event.get("item_id")})["arguments"] += event[
                    "delta"
                ]
            case "response.function_call_arguments.done":
                if not isinstance(event.get("arguments"), str):
                    raise protocol(
                        "malformed_function_call: arguments are not a string"
                    )
                streamed_call({"id": event.get("item_id")})["done"] = event["arguments"]

    try:
        try:
            result = served.infer(prepared_request, infer_step, on_event=on_event)
        except StepInvalid as invalid:
            raise protocol(f"{invalid.code}: {invalid.cause}") from invalid
        if turn is not None and turn != result["turn"]:
            raise protocol("Responses changed the turn identity")
        turn = result["turn"]
        calls = result.pop("function_calls")
        final = {call.item: call for call in calls}
        if result.get("disposition") == StepDisposition.OUTPUT_LIMIT:
            streamed_calls.clear()  # The call that the limit cut is not in the receipt.
        if streamed_calls.keys() - final.keys():
            raise protocol(
                "function_call_stream_mismatch: streamed call missing from response"
            )
        for item, seen in streamed_calls.items():
            call = final[item]
            done = seen.get("done", seen["arguments"])
            if (
                seen.get("call_id", call.call_id) != call.call_id
                or seen.get("name", call.name) != call.name
                or seen["arguments"] not in ("", call.arguments)
                or done != call.arguments
            ):
                raise protocol(
                    "function_call_stream_mismatch: streamed call differs from response"
                )
        for message in result.pop("messages"):
            stream.complete_message(
                message_id(message["item"], message["content_index"]),
                message["text"],
                phase=MessagePhase.FINAL,
            )
        messages = stream.results()
        if any(not message["stream_final"] for message in messages):
            raise ProviderFault(Code.INCOMPLETE)
        from .context_selection import project_context_receipt

        preparation = hooks.last_preparation
        selection = project_context_receipt(None if preparation is None else preparation.project_context)
        return frame(
            "step.receipt",
            **result,
            messages=messages,
            function_calls=[call.wire() for call in calls],
            **({} if selection is None else {"project_context": selection}),
        )
    except Exception as error:
        fault = ProviderFault(exception_fault(error))
        messages = stream.results()
        if messages and turn is not None:
            # Text only: a partial step never reports function calls, so none can be dispatched.
            fault.partial_receipt = frame(
                "step.receipt",
                provider=request.get("provider", "inkling-2-mini"),
                turn=turn,
                step=request.get("step"),
                messages=messages,
                function_calls=[],
                usage=None,
                history_verified=False,
            )
        raise fault from error


async def adapter():
    initial_ppid = os.getppid()
    reader = asyncio.StreamReader(limit=AdapterBudgets.resolve({}).adapter_line_bytes)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        raw = await reader.readline()
        if not raw:
            raise ProviderFault(
                Fault(Code.PROVIDER_DISCONNECTED, "adapter startup request closed")
            )
        request = json.loads(raw)
        if request["provider"] in RETIRED_PROVIDERS:
            raise ProviderFault(Fault(Code.PROVIDER_RETIRED, RETIRED_PROVIDER_MESSAGE))
        if turn_image(request):
            raise ProviderFault(Code.IMAGE_PROVIDER_UNSUPPORTED)
        if request["provider"] == "synth-swarms":
            try:
                if _public(request):
                    raise EditionUnavailable(Feature.HOSTED_SERVICES)
                services = require_feature(Feature.HOSTED_SERVICES)
            except EditionUnavailable as refusal:
                raise ProviderFault(
                    Fault(Code.PROVIDER_UNAVAILABLE, f"{refusal.code}:synth-swarms")
                ) from refusal
            from synth_ai.errors import SynthError

            try:
                return frame("receipt", **services.launch_swarm(request))
            except SynthError as error:
                raise ProviderFault(swarms_fault(error)) from error
        if request["provider"] == "chatgpt-subscription" and request.get("kind") == "step":
            from .codex_sub import infer_step as infer_codex_step

            return infer_shoal_step(_bind_workspace_project_context(request), infer_codex_step)
        if request["provider"] == "inkling-2-mini" and request.get("kind") == "step":
            from .shoal import infer_step, supervisor_custody

            custody = supervisor_custody(parent_pid=initial_ppid, watch_stdio=True)
            import signal

            from .shoal_cancellation import Requested, interrupt

            previous = signal.signal(signal.SIGUSR1, interrupt)
            try:
                return infer_shoal_step(
                    _bind_workspace_project_context(request),
                    partial(infer_step, has_custody=custody),
                )
            except Requested as cancellation:
                raise ProviderFault(Fault(Code.CANCEL_REQUESTED, "shoal_cancel_unconfirmed")) from cancellation
            finally:
                signal.signal(signal.SIGUSR1, previous)
        if request["provider"] == "inkling-2-mini":
            from .shoal import infer_turn, supervisor_custody

            custody = supervisor_custody(parent_pid=initial_ppid, watch_stdio=True)
            request = _bind_workspace_project_context(request | {"context": _core_status_context(request)})
            return infer_shoal_turn(request, partial(infer_turn, has_custody=custody))
        raise ValueError("Unsupported provider")
    finally:
        transport.close()


def _emit_fault(error: Exception) -> None:
    from .shoal import AttemptCustodyLost

    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    fault_frame = frame("fault", fault=exception_fault(error).wire())
    if isinstance(error, ProviderFault) and error.partial_receipt is not None:
        fault_frame["partial_receipt"] = error.partial_receipt
    try:
        emit(fault_frame)
    except BrokenPipeError:
        if isinstance(error, AttemptCustodyLost) or isinstance(error.__cause__, AttemptCustodyLost):
            return
        raise


def main():
    try:
        receipt = asyncio.run(adapter())
        if receipt is not None:
            emit(receipt)
    except Exception as exc:  # noqa: BLE001 - the process boundary; every failure becomes a typed fault
        _emit_fault(exc)


if __name__ == "__main__":
    main()
