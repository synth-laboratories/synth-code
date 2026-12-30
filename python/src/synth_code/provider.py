"""Bounded stdio provider adapter for Shoal-served Inkling and Synth Swarms turns."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from enum import StrEnum
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from .agent_accounts import Connection, by_provider
from .edition import Edition, EditionUnavailable, Feature, require_feature
from .image_input import turn_image
from .limits import LIMITS
from .live_thinking import LiveActivity
from .model_routes import provider_routes
from .outgoing import keep_here, kept_here, without_lines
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
from .this_mac_only import parted

if TYPE_CHECKING:
    from types import ModuleType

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

    def __init__(self, clock: Callable[[], float], activity: LiveActivity) -> None:
        self._clock = clock
        self._told = clock()
        self.activity = activity

    def observe(self, event: Mapping[str, object]) -> None:
        # A connected desktop follows pushes. A count makes successive progress
        # notifications distinct, without displaying any of the streamed content.
        if label := self.activity.note(event):
            self._told = self._clock()
            emit(frame("turn.progress", label=label))

    def unseen_delta(self) -> None:
        now = self._clock()
        if now - self._told >= self.EVERY_SECONDS:
            self._told = now
            emit(frame("turn.progress", label=RequestStage.DISPATCHED.value))


class _TokenClock:
    """When the model's tokens came, in milliseconds since the step's request."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._began = clock()
        self._seen: dict[str, int] = {}

    def _now(self) -> int:
        return round((self._clock() - self._began) * 1000)

    def note(self, event: dict) -> None:
        from .shoal import RETRYING_EVENT
        from .shoal_stream import PROGRESS_DELTAS

        kind = event.get("type")
        if kind == RETRYING_EVENT:
            self._seen.clear()  # The next attempt answers; this one wrote nothing.
        elif kind == "synth_code.shoal_accepted":
            self._seen["accepted_ms"] = self._now()
        elif kind in PROGRESS_DELTAS and event.get("delta"):
            now = self._now()
            self._seen.setdefault("first_token_ms", now)
            self._seen["last_token_ms"] = now

    def wire(self) -> dict[str, int]:
        return {**self._seen, "answered_ms": self._now()}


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


# Index Lite and Rhodes Lite name their own steps this way. A person was told that such a step sends
# the question and the passages, so their memory and preferences may not join it.
_LITE_STEP = "research/"


def _bind_workspace_project_context(request: dict) -> dict:
    """Bind the daemon's active workspace when local preference or recall stores exist."""
    if str(request.get("identity", "")).startswith(_LITE_STEP):
        return request
    if any(request.get(key) is not None for key in ("project_context", "project_id", "workspace", "lab_package")):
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
            case "synth_code.secrets_removed":
                _note_secrets_removed(request, event["count"])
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

    tokens = _TokenClock(clock)
    activity = LiveActivity(request, clock)
    try:
        with served_step(request, Path.cwd(), lambda label: emit(frame("turn.progress", label=label))) as served:
            return _infer_served_step(
                served, infer_step, runtime_hooks=runtime_hooks, working=_StillWorking(clock, activity), tokens=tokens
            )
    finally:
        activity.clear()


def _infer_served_step(served: ServedStep, infer_step, *, runtime_hooks, working: _StillWorking, tokens: _TokenClock):
    from .provider_runtime_hooks import ProviderStepRuntimeHooks
    from .shoal import RETRYING_EVENT, StepDisposition, StepInvalid

    request = served.request
    hooks = (
        runtime_hooks
        if runtime_hooks is not None
        else ProviderStepRuntimeHooks.from_request(request)
    )
    prepared_request = hooks.prepare_request(request)
    if kept_here() and not served.replaces_model and _stays_here(request):
        prepared_request = {**prepared_request, "instructions": kept_here().added_to(prepared_request["instructions"])}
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
        tokens.note(event)
        working.observe(event)
        if event.get("type") == RETRYING_EVENT:
            # The throttled attempt produced no output or call; the re-send opens a new response.
            turn = None
            working.activity.clear()
            _retrying(stream, event)
            return
        match event.get("type"):
            case "response.created":
                turn = event["response"]["id"]
            case "synth_code.secrets_removed":
                _note_secrets_removed(request, event["count"])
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
            case "synth_code.chat_tool_delta":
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
                # Text beside a tool call is said on the way; the turn's answer is a step without one.
                phase=MessagePhase.COMMENTARY if calls else MessagePhase.FINAL,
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
            timing=tokens.wire(),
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


def _load_step_modules() -> None:
    """Load what a model step uses before its request comes, so that a process started ahead of the step loses
    no time. Reads no credential: those are read for each request, after it."""
    from . import (  # noqa: F401
        context_selection,
        core_accounts,
        enrollment,
        grant,
        lease_renewal,
        provider_runtime_hooks,
        shoal,
        shoal_cancellation,
        shoal_connection,
    )
    from .step_services import adapter as step_adapter  # noqa: F401

    core_accounts.load()

    shoal.tls_context()


@contextmanager
def _stoppable(cause: str) -> Iterator[None]:
    """The runtime stops the step inside with SIGUSR1. A stop that nothing inside answers ends as CAUSE."""
    import signal

    from .shoal_cancellation import Requested, interrupt

    previous = signal.signal(signal.SIGUSR1, interrupt)
    try:
        yield
    except Requested as stop:
        raise ProviderFault(Fault(Code.CANCEL_REQUESTED, cause)) from stop
    finally:
        signal.signal(signal.SIGUSR1, previous)


def _ending_at_stop(infer_step):
    """INFER_STEP of a route with nothing to cancel at the service: a stop is a fault that keeps the text so far."""

    def infer(step, **options):
        from .shoal_cancellation import Requested

        try:
            return infer_step(step, **options)
        except Requested as stop:
            raise ProviderFault(Fault(Code.CANCEL_REQUESTED, "operator requested cancellation")) from stop

    return infer


def _note_sign_in(request: Mapping[str, object]) -> None:
    """Note which Synth sign-in the turn began with, whatever its model: a later call of it may be paid."""
    from . import turn_account
    from .shoal import managed_run

    try:
        side = request.get("role") == "side" and not managed_run(request["identity"])
        turn_account.begin(request["identity"], request.get("started_by"), side=side)
    except Exception as error:  # noqa: BLE001 - a model of another provider needs no Synth sign-in
        print(f"turn_sign_in_not_noted cause={type(error).__name__}", file=sys.stderr)


def _swarms(request: Mapping[str, object]) -> ModuleType:
    """The module that launches a swarm. An edition without one says so before any rule of the project is asked."""
    try:
        if _public(request):
            raise EditionUnavailable(Feature.HOSTED_SERVICES)
        return require_feature(Feature.HOSTED_SERVICES)
    except EditionUnavailable as refusal:
        raise ProviderFault(Fault(Code.PROVIDER_UNAVAILABLE, f"{refusal.code}:synth-swarms")) from refusal


def _require_model_access(request: Mapping[str, object]) -> None:
    """Refuse a request to a model that the person did not let see this project, and note one that goes on. The runtime
    works in the project."""
    from . import company_blocks, core_accounts, lab_session, run_reach
    from .model_access import Route
    from .model_request import RequestRefused, admit
    from .project_rules import Label, RulesUnreadable

    routes = provider_routes(request["provider"])
    if routes is None and lab_session.FIELD in request:
        raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, "A package goes to one model, not to this service"))
    if routes is None:  # Swarms has its own card, but a block in every project holds; other names the dispatch refuses.
        try:
            blocked = company_blocks.reason((("synth", "Synth"),))
        except RulesUnreadable as error:
            raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, str(error))) from error
        if blocked is not None:
            raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, blocked))
        if request["provider"] == "synth-swarms":  # Its companies are not on the list, so only an open project lets it.
            try:
                run_reach.admit_swarm(run_reach.state_folder(), Path.cwd(), str(request["identity"]).split("/", 1)[0],
                                      Route("synth-swarms", "Synth Swarms"), starts=True)
            except RequestRefused as refused:
                raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, refused.detail)) from refused
        return
    if lab_session.FIELD in request:  # The person's yes to one package, and to nothing else of the project.
        try:
            lab_session.admit(Path.cwd(), Route(routes.id, request.get("model") or routes.default_model), request)
        except RequestRefused as refused:
            raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, refused.detail)) from refused
        return
    if core_accounts.stand_in():
        return
    try:  # What the runtime keeps of the files that this session read; it says nothing when none had a label (`session_label.rs`).
        read = Label[str(request.get("session_label", "public")).upper()]
    except KeyError as error:
        raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, "The label of this session is not known")) from error
    try:
        here, route = Path.cwd(), Route(routes.id, request.get("model") or routes.default_model)
        run = str(request["identity"]).split("/", 1)[0]  # The runtime names a turn RUN/ROLE/TURN/REVISION.
        run_reach.admit_request(run_reach.state_folder(), here, run, str(request.get("role") or ""), route,
                                request.get("read_projects") or ())
        admit(here, route, read=read)
    except RequestRefused as refused:
        raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, refused.detail)) from refused


def _note_secrets_removed(request: Mapping[str, object], count: int) -> None:
    """Say that secrets stay out of the request that is about to leave, now and in the record of the project."""
    from . import sent_log

    emit(frame("turn.progress", label=f"Took {count} {'secret' if count == 1 else 'secrets'} out of the request"))
    routes = provider_routes(request["provider"])
    try:
        sent_log.note_removed(Path.cwd(), routes.id, request.get("model") or routes.default_model, count)
    except sent_log.SentLogUnusable as error:
        raise ProviderFault(Fault(Code.MODEL_NOT_ALLOWED, str(error))) from error


def _stays_here(request: Mapping[str, object]) -> bool:
    """Whether the model of REQUEST runs on this Mac."""
    from .model_access import Route
    from .route_trust import Security

    routes = provider_routes(request["provider"])
    return routes is not None and Route(
        routes.id, request.get("model") or routes.default_model).trust.security is Security.THIS_MAC


async def adapter():
    initial_ppid = os.getppid()
    _load_step_modules()
    from .shoal_connection import CONNECT_ARGUMENT

    if CONNECT_ARGUMENT in sys.argv[1:]:
        from .shoal import open_step_connection

        open_step_connection()
    reader = asyncio.StreamReader(limit=AdapterBudgets.resolve({}).adapter_line_bytes)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    try:
        from . import core_accounts

        while True:  # The runtime asks who is signed in as often as a turn waits; then one step comes, or the end.
            raw = await reader.readline()
            if not raw:
                raise ProviderFault(
                    Fault(Code.PROVIDER_DISCONNECTED, "adapter startup request closed")
                )
            request = json.loads(raw)
            if request.get("kind") != "accounts":
                break
            emit(frame("accounts", standing=core_accounts.standing()))
        if request.get("kind") == "step":
            _note_sign_in(request)
        if request["provider"] in RETIRED_PROVIDERS:
            raise ProviderFault(Fault(Code.PROVIDER_RETIRED, RETIRED_PROVIDER_MESSAGE))
        if turn_image(request):
            raise ProviderFault(Code.IMAGE_PROVIDER_UNSUPPORTED)
        services = _swarms(request) if request["provider"] == "synth-swarms" else None
        _require_model_access(request)
        request, lines = parted(request)
        keep_here(lines, leaves=not _stays_here(request))
        if services is not None:
            from synth_ai.errors import SynthError

            try:
                return frame("receipt", **services.launch_swarm(without_lines(request)))
            except SynthError as error:
                raise ProviderFault(swarms_fault(error)) from error
        if request["provider"] == "chatgpt-subscription" and request.get("kind") == "step":
            from . import turn_account
            from .codex_sub import infer_step as infer_codex_step

            with _stoppable("operator requested cancellation"):
                first_send = True

                def admit_auth(auth):
                    nonlocal first_send
                    # The first request passed project admission above. A delayed resend
                    # needs its own permission, even when the sign-in has not changed.
                    if not first_send:
                        _require_model_access(request)
                    turn_account.keep_codex(request["identity"], auth, step=request["step"])
                    first_send = False
                    return turn_account.claim_codex(request["identity"], request["step"])

                return infer_shoal_step(
                    _bind_workspace_project_context(request),
                    _ending_at_stop(partial(infer_codex_step, admit_auth=admit_auth)),
                )
        keyed = by_provider(request["provider"])
        if keyed is not None and keyed.connection is Connection.API_KEY and request.get("kind") == "step":
            from .chat_step import infer_step as infer_chat_step

            with _stoppable("operator requested cancellation"):
                return infer_shoal_step(
                    _bind_workspace_project_context(request), _ending_at_stop(partial(infer_chat_step, keyed)))
        if request["provider"] == "reflection-subscription" and request.get("kind") == "step":
            from .reflection_sub import infer_step as infer_reflection_step

            with _stoppable("operator requested cancellation"):
                return infer_shoal_step(_bind_workspace_project_context(request), _ending_at_stop(infer_reflection_step))
        if request["provider"] == "on-device" and request.get("kind") == "step":
            from .on_device import infer_step as infer_on_device_step

            with _stoppable("operator requested cancellation"):
                return infer_shoal_step(_bind_workspace_project_context(request), _ending_at_stop(infer_on_device_step))
        if request["provider"] == "inkling-2-mini" and request.get("kind") == "step":
            from .shoal import infer_step, supervisor_custody

            custody = supervisor_custody(parent_pid=initial_ppid, watch_stdio=True)
            with _stoppable("shoal_cancel_unconfirmed"):
                return infer_shoal_step(
                    _bind_workspace_project_context(request),
                    partial(infer_step, has_custody=custody),
                )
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
    from . import checked_text, outgoing

    try:
        outgoing.remember(checked_text.saved())  # each step of an agent is a process of its own
        receipt = asyncio.run(adapter())
        if receipt is not None:
            emit(receipt)
    except Exception as exc:  # noqa: BLE001 - the process boundary; every failure becomes a typed fault
        _emit_fault(exc)


if __name__ == "__main__":
    main()
