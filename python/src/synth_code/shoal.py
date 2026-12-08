"""One admitted Responses turn using a pre-scoped customer session."""

from __future__ import annotations

import hashlib
import json
import math
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from time import monotonic
from urllib import error, parse, request

import certifi

from .accounting import receipt_accounting
from .limits import LIMITS

__all__ = [
    "FunctionCall",
    "SameOrigin",
    "StepInvalid",
    "StepInvalidCode",
    "StepRole",
    "function_calls",
    "infer_step",
    "infer_turn",
    "opener",
    "refusal_code",
    "request_step",
    "request_turn",
    "step_body",
    "step_idempotency_key",
    "step_messages",
    "tls_context",
    "turn_conversation_key",
]

# The runtime owns the total adapter deadline. Let a queued response stay quiet
# on the socket longer than a short connect-style timeout would allow.
SOCKET_IDLE_TIMEOUT_SECONDS = LIMITS.provider_socket_idle_timeout_seconds
STREAM_PROGRESS_TIMEOUT_SECONDS = LIMITS.provider_stream_progress_timeout_seconds
_PROGRESS_DELTAS = frozenset({
    "response.output_text.delta",
    "response.refusal.delta",
    "response.reasoning_text.delta",
    "response.reasoning_summary_text.delta",
    "response.function_call_arguments.delta",
})


class ShoalError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        stage: str | None = None,
        retry_after: float | None = None,
    ):
        self.code = code
        self.status = status
        # The refusing service's stage when its body names one (Gateway `call_admission`).
        self.stage = stage
        # Server-requested retry delay in seconds (from JSON `retry_after_ms` or HTTP `Retry-After`).
        self.retry_after = retry_after
        self.response_started = False
        self.shoal_response_id: str | None = None
        super().__init__(
            f"Shoal HTTP {status}: {code}"
            if status is not None
            else f"Shoal failed: {code}"
        )


class ResponseProgressTimeout(TimeoutError):
    """A started SSE response stopped producing model output."""


class SameOrigin(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Inference credential redirect refused")


@cache
def tls_context() -> ssl.SSLContext:
    """Verify servers against certifi's bundle, independent of the host's trust store."""
    return ssl.create_default_context(cafile=certifi.where())


def opener() -> request.OpenerDirector:
    """Same-origin HTTPS opener for credentialed account and inference calls."""
    return request.build_opener(SameOrigin(), request.HTTPSHandler(context=tls_context()))


def response_body(response, on_delta, on_event, *, line_bytes, stream_bytes, clock=monotonic):
    if response.headers.get_content_type() != "text/event-stream":
        body = response.read(line_bytes + 1)
        if len(body) > line_bytes:
            raise ValueError("Response exceeded byte limit")
        return json.loads(body)
    size = 0
    event_size = 0
    pieces = []
    deadline = clock() + STREAM_PROGRESS_TIMEOUT_SECONDS

    def consume():
        nonlocal deadline
        event = json.loads(b"\n".join(pieces))
        kind = event.get("type")
        delta = event.get("delta")
        if kind in _PROGRESS_DELTAS and isinstance(delta, str) and delta:
            deadline = clock() + STREAM_PROGRESS_TIMEOUT_SECONDS
        if on_event is not None:
            on_event(event)
        if kind == "response.output_text.delta" and on_delta is not None:
            on_delta(event["delta"])
        elif kind == "response.completed":
            return event["response"]
        elif kind == "response.incomplete":
            raise ShoalError("incomplete_response")
        elif kind in ("error", "response.failed"):
            code = event.get("code") or (
                event.get("response", {}).get("error") or {}
            ).get("code")
            raise ShoalError(code if isinstance(code, str) else "untyped_stream_error")
        return None

    while line := response.readline(line_bytes + 1):
        if clock() >= deadline:
            raise ResponseProgressTimeout("Shoal stream stopped producing model output")
        size += len(line)
        event_size += len(line)
        if size > stream_bytes or event_size > line_bytes:
            raise ShoalError("response_too_large")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data = line[5:].lstrip()
            if data == b"[DONE]":
                break
            pieces.append(data)
        elif not line:
            event_size = 0
            if pieces:
                complete = consume()
                pieces.clear()
                if complete is not None:
                    return complete
    if pieces and (complete := consume()) is not None:
        return complete
    raise ShoalError("incomplete_stream")


def _endpoint():
    """Resolve the Shoal origin and credential: (origin, token, organization, fixture)."""
    from .edition import beta_env, qualification_shoal_origin
    from .enrollment import SHOAL

    if (twin := qualification_shoal_origin()) is not None:
        return twin, "fixture-only", None, True
    origin = beta_env("SYNTH_CODE_SHOAL_ORIGIN", SHOAL)
    url = parse.urlsplit(origin)
    fixture = (
        url.scheme == "http"
        and url.hostname == "127.0.0.1"
        and beta_env("SYNTH_CODE_FIXTURE") == "1"
    )
    if (
        (url.scheme != "https" and not fixture)
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or url.username
    ):
        raise ValueError("Invalid Shoal origin")
    from .grant import read

    token, organization = ("fixture-only", None) if fixture else read(origin)
    return origin, token, organization, fixture


# Single-shot turns share the step output budget: Inkling spends reasoning tokens from the
# same `max_output_tokens`, so no role (side included) gets a lower provider cap.
TURN_OUTPUT_TOKENS = LIMITS.step_output_tokens


def turn_conversation_key(identity: str) -> str:
    """`sha256(identity + "\x1f" + "turn")`: a single-shot turn's `prompt_cache_key`.

    The Gateway refuses a catalog-bound call without a conversation identity
    (`binding_identity_missing`); see `step_conversation_key`. The single-shot request
    identity (`<journal>/<run>/<role>/<turn>/<revision>`) already names the role, and its
    journal namespace keeps state directories that reuse run and turn ids apart. The suffix
    keeps the cache key distinct from the turn's `Idempotency-Key` (`sha256(identity)`).
    """
    return hashlib.sha256(f"{identity}\x1fturn".encode()).hexdigest()


def infer_turn(turn, on_delta=None, *, on_event=None):
    from .edition import beta_env

    origin, token, organization, fixture = _endpoint()
    return request_turn(
        turn,
        origin=origin,
        token=token,
        organization=organization,
        fixture=fixture,
        output_limit=TURN_OUTPUT_TOKENS,
        opener=opener(),
        on_delta=on_delta,
        on_event=on_event,
        checkpoint=beta_env("SYNTH_CODE_INFERENCE_CHECKPOINT"),
    )


def infer_step(step, *, on_event=None):
    """Send one version-3 `step` frame to Shoal and return its step receipt."""
    from .edition import beta_env

    origin, token, organization, fixture = _endpoint()
    return request_step(
        step,
        origin=origin,
        token=token,
        organization=organization,
        fixture=fixture,
        opener=opener(),
        on_event=on_event,
        checkpoint=beta_env("SYNTH_CODE_INFERENCE_CHECKPOINT"),
    )


def request_turn(
    turn,
    *,
    origin,
    token,
    organization,
    fixture,
    output_limit,
    opener,
    on_delta=None,
    checkpoint=None,
    on_event=None,
    effort=None,
):
    """One single-shot turn. `effort` is the admitted offer's reasoning effort on a
    catalog-bound Gateway session, which must repeat it; hosted Shoal passes None."""
    from .provider_frames import AdapterBudgets

    if effort is not None and effort not in GATEWAY_EFFORTS:
        raise ValueError(f"effort {effort!r} is not a Gateway effort")
    budgets = AdapterBudgets.resolve(turn)
    data = {
        "model": "inkling-2-mini",
        "input": turn["context"],
        "max_output_tokens": output_limit,
        "prompt_cache_key": turn_conversation_key(turn["request_identity"]),
        "stream": on_delta is not None or on_event is not None,
    }
    if effort is not None:
        data["reasoning"] = {"effort": effort}
    key = hashlib.sha256(turn["request_identity"].encode()).hexdigest()
    result = _post(
        data,
        key,
        origin=origin,
        token=token,
        opener=opener,
        budgets=budgets,
        on_delta=on_delta,
        on_event=on_event,
    )
    served = _served(result, organization=organization, checkpoint=checkpoint)
    messages = output_messages(result)
    if not messages:
        raise ValueError("Missing model output")
    return {
        "provider": "inkling-2-mini",
        "organization": organization,
        "request_idempotency_key": key,
        **served,
        "thread": None,
        "turn": result["id"],
        "messages": messages,
        "usage": result.get("usage"),
        "fixture": fixture,
        "history_verified": False,
    }


def refusal_code(payload: object) -> str:
    """The upstream code of an HTTP refusal body, or `untyped_http_error` when it carries none.

    Shoal and OpenAI-style bodies nest it (`{"error": {"code": ...}}`); the Synth Responses
    gateway puts it at the top level (`{"error_code": ..., "message": ...}`).
    """
    if not isinstance(payload, Mapping):
        return "untyped_http_error"
    problem = payload.get("error")
    for code in (
        problem.get("code") if isinstance(problem, Mapping) else None,
        payload.get("error_code"),
    ):
        if _nonempty(code):
            return code
    return "untyped_http_error"


def refusal_stage(payload: object) -> str | None:
    """The stage an HTTP refusal body names (nested ``error.stage`` or top-level ``stage``), if any."""
    if not isinstance(payload, Mapping):
        return None
    problem = payload.get("error")
    for stage in (problem.get("stage") if isinstance(problem, Mapping) else None, payload.get("stage")):
        if _nonempty(stage):
            return stage
    return None


def _retry_after_ms(payload: object) -> float | None:
    """Server-requested retry delay in seconds from JSON `retry_after_ms` (nested or top-level)."""
    if not isinstance(payload, Mapping):
        return None
    problem = payload.get("error")
    for raw in (
        problem.get("retry_after_ms") if isinstance(problem, Mapping) else None,
        payload.get("retry_after_ms"),
    ):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            seconds = float(raw) / 1000.0
            if math.isfinite(seconds) and seconds > 0:
                return seconds
    return None


def _retry_after_header(headers: object) -> float | None:
    """Numeric `Retry-After` HTTP header delay in seconds, if positive and finite."""
    if headers is None:
        return None
    raw: object = None
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                raw = value
                break
    elif hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    if not isinstance(raw, str):
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _refusal_retry_after(payload: object, headers: object) -> float | None:
    if (from_body := _retry_after_ms(payload)) is not None:
        return from_body
    return _retry_after_header(headers)


# The Gateway admits one call per reservation; a concurrent call on the same credential is
# refused before dispatch (`prior_call_in_flight`, 503, retryable) until the prior settles.
# The slot Gateway reports the same concurrent-call hold as `rate_hold` (SYN-6247 live
# delegation: two subagents stepping at once); transient admission/capacity holds share this
# bounded wait budget.
ADMISSION_WAIT_SECONDS = LIMITS.provider_admission_wait_seconds
ERROR_BODY_BYTES_MAX = LIMITS.shoal_error_body_bytes_max
_ADMISSION_BACKOFF_SECONDS = (0.25, 0.5, 1.0, 2.0)
_ADMISSION_REFUSALS = frozenset({
    "prior_call_in_flight",
    "rate_hold",
    "call_in_progress",
    "concurrency_hold",
    "account_rate_limited",
    "overloaded",
    "call_admission_timeout",
    "concurrency_limit",
    "request_rate_limit",
    "token_rate_limit",
    "user_concurrency_limit",
    "user_rate_limit",
    "queue_full",
    "session_turn_in_flight",
    "session_capacity_saturated",
    "model_capacity_limit",
    "provider_rate_limited",
})


def _post(data, key, *, origin, token, opener, budgets, on_delta, on_event, clock=monotonic, sleep=None):
    """POST once; wait out admission refusals for at most `ADMISSION_WAIT_SECONDS`.

    The refused attempt never reached the provider, so the retry reuses the Idempotency-Key.
    """
    from time import sleep as default_sleep

    sleep = sleep or default_sleep
    deadline = clock() + ADMISSION_WAIT_SECONDS
    attempt = 0
    while True:
        try:
            return _post_once(
                data, key, origin=origin, token=token, opener=opener, budgets=budgets,
                on_delta=on_delta, on_event=on_event,
            )
        except ShoalError as refusal:
            remaining = deadline - clock()
            if refusal.response_started or refusal.code not in _ADMISSION_REFUSALS or remaining <= 0:
                raise
            if refusal.retry_after is not None:
                delay = min(refusal.retry_after, remaining)
            else:
                delay = _ADMISSION_BACKOFF_SECONDS[min(attempt, len(_ADMISSION_BACKOFF_SECONDS) - 1)]
                if delay > remaining:
                    raise
            attempt += 1
            sleep(delay)


def _post_once(data, key, *, origin, token, opener, budgets, on_delta, on_event):
    req = request.Request(
        origin.rstrip("/") + "/v1/responses",
        data=json.dumps(data).encode(),
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        },
    )
    try:
        with opener.open(req, timeout=SOCKET_IDLE_TIMEOUT_SECONDS) as response:
            raw_response_id = response.headers.get("X-Shoal-Response-Id")
            response_id = (
                raw_response_id
                if isinstance(raw_response_id, str)
                and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw_response_id)
                else None
            )
            try:
                result = response_body(
                    response,
                    on_delta,
                    on_event,
                    line_bytes=budgets.provider_line_bytes,
                    stream_bytes=budgets.adapter_stdout_bytes,
                )
            except ShoalError as failure:
                failure.response_started = True
                failure.shoal_response_id = response_id
                raise
            except (OSError, ValueError) as failure:
                from dataclasses import replace

                from .provider_fault import ProviderFault, exception_fault

                if response_id is None:
                    raise
                fault = replace(exception_fault(failure), shoal_response_id=response_id)
                raise ProviderFault(fault) from failure
    except error.HTTPError as exc:
        try:
            raw = exc.read(ERROR_BODY_BYTES_MAX + 1)
            if len(raw) > ERROR_BODY_BYTES_MAX:
                raise ValueError("HTTP error body exceeded byte limit")
            payload = json.loads(raw)
        except (OSError, ValueError) as decode_error:
            raise ShoalError(
                "invalid_http_error_body", status=exc.code
            ) from decode_error
        raise ShoalError(
            refusal_code(payload),
            status=exc.code,
            stage=refusal_stage(payload),
            retry_after=_refusal_retry_after(payload, exc.headers),
        ) from exc
    except error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError("Shoal response timed out") from exc
        raise
    return result


def _served(result, *, organization, checkpoint):
    """Check the served envelope and return the receipt fields Shoal reported."""
    shoal_meta = result.get("shoal") if isinstance(result.get("shoal"), dict) else {}
    pricing = (
        shoal_meta.get("pricing") if isinstance(shoal_meta.get("pricing"), dict) else {}
    )
    served_checkpoint = shoal_meta.get("model_artifact_id") or result.get("checkpoint")
    # Shoal's receipt and Core's usage record are distinct accounting identities;
    # never substitute one for the other or infer funding from pricing fields.
    customer_pricing = {
        field: pricing[field]
        for field in (
            "schema_version",
            "status",
            "charge_kind",
            "basis",
            "currency",
            "charge",
            "tariff_id",
            "tariff_version",
            "quote_id",
            "quoted_charge",
        )
        if field in pricing
    }
    if result.get("model") != "inkling-2-mini" or (
        checkpoint and served_checkpoint != checkpoint
    ):
        raise ValueError("Served model or checkpoint differs from grant")
    if (
        organization
        and result.get("organization_id")
        and result["organization_id"] != organization
    ):
        raise ShoalError("account_org_mismatch", status=403)
    if result.get("status") != "completed" or not result.get("id"):
        raise ShoalError("incomplete_response")
    return {
        "shoal_receipt_id": shoal_meta.get("receipt_id"),
        # Production Shoal sends neither field; record a typed marker, not `null`.
        "accounting": receipt_accounting(result),
        "pricing": customer_pricing or None,
        "model": result["model"],
        "checkpoint": served_checkpoint,
    }


def output_messages(result):
    return [
        {"item": item["id"], "content_index": content_index, "text": part["text"]}
        for item in result["output"]
        if item.get("type", "message") == "message"
        for content_index, part in enumerate(item.get("content", []))
        if part.get("type") == "output_text"
    ]


# --- Temper tool loop: one stateless Responses step (TEMPER_TOOL_LOOP.md sections 2, 5, 6) ---

STEP_FRAME_VERSION = 3
STEP_MODEL = "inkling-2-mini"
# Shoal's per-step cap on returned function calls (contract section 6).
MAX_TOOL_CALLS = LIMITS.step_tool_calls_max
# One output cap for every role. Function-call arguments may carry up to 24 KiB of file
# content plus JSON escaping, and Inkling spends reasoning tokens from the same budget, so a
# side step gets no lower provider cap: its brevity comes from its instructions.
STEP_OUTPUT_TOKENS = LIMITS.step_output_tokens
INPUT_ITEM_TYPES = frozenset({"message", "function_call", "function_call_output"})


class StepRole(StrEnum):
    CORE = "core"
    SIDE = "side"
    DELEGATE = "delegate"

    @property
    def output_limit(self) -> int:
        return STEP_OUTPUT_TOKENS

    @property
    def uses_tools(self) -> bool:
        return self is not StepRole.SIDE


class StepInvalidCode(StrEnum):
    # The Rust step frame does not match the version-3 contract; nothing was sent.
    STEP_REQUEST_INVALID = "step_request_invalid"
    # Shoal returned a `function_call` item that is not a complete, well-typed call.
    MALFORMED_FUNCTION_CALL = "malformed_function_call"
    # The streamed function call differs from the call in the completed response.
    FUNCTION_CALL_STREAM_MISMATCH = "function_call_stream_mismatch"
    # Shoal returned more calls than `max_tool_calls`, or calls when tools were off.
    FUNCTION_CALL_BUDGET_EXCEEDED = "function_call_budget_exceeded"
    # A completed response carried neither text nor a function call.
    EMPTY_STEP_OUTPUT = "empty_step_output"


class StepInvalid(ValueError):
    """A step request or answer refused with a stable code and the reason."""

    def __init__(self, code: StepInvalidCode, cause: str) -> None:
        self.code = code
        self.cause = cause
        super().__init__(f"{code}: {cause}")


@dataclass(frozen=True, slots=True)
class FunctionCall:
    item: str
    call_id: str
    name: str
    arguments: str

    def wire(self) -> dict[str, str]:
        return {"call_id": self.call_id, "name": self.name, "arguments": self.arguments}


# The catalog efforts a Gateway admission can bind (responses-gateway `catalog::Effort`).
GATEWAY_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


def step_idempotency_key(identity: str, step: int) -> str:
    """`sha256(identity + "\x1f" + step)`: one key per step, stable across replays."""
    return hashlib.sha256(f"{identity}\x1f{step}".encode()).hexdigest()


def budget_resend_key(key: str, resend: object) -> str:
    """The Idempotency-Key a step's call is sent under (SYN-6436 budget402).

    The runtime re-sends a step whose budget carve Shoal refused (402
    `shoal_budget_limit_exceeded`) once a sibling call settles, numbering the re-sends from 1
    in the frame's `budget_resend`. Shoal replays a stored funding refusal for a key it has
    seen, so each re-send derives a fresh key: `<key>:budget-resend-<n>`, deterministic from
    the step key and the count, so a replayed step derives the same keys. Safe only because
    a funding refusal executed nothing. Absent means the step's own key.
    """
    if resend is None:
        return key
    if type(resend) is not int or resend < 1:
        raise _refuse_request("budget_resend is not a positive integer")
    return f"{key}:budget-resend-{resend}"


def step_conversation_key(identity: str, role: StepRole) -> str:
    """`sha256(identity + "\x1f" + role)`: the step's `prompt_cache_key`.

    The Gateway binds a catalog-bound call to its conversation (`prompt_cache_key`, else the
    admission's `credential_session_id`, else `binding_identity_missing`); Core's own callers
    send the key and leave `credential_session_id` to actor execution sessions. One key per
    append-only input stream: a turn's steps of one role extend one history, and roles differ
    in instructions. 64 hex characters, within Shoal's `prompt_cache_key` bounds.
    """
    return hashlib.sha256(f"{identity}\x1f{role}".encode()).hexdigest()


def _refuse_request(cause: str) -> StepInvalid:
    return StepInvalid(StepInvalidCode.STEP_REQUEST_INVALID, cause)


def _nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _input_item(index: int, item: object) -> Mapping[str, object]:
    if not isinstance(item, Mapping) or item.get("type") not in INPUT_ITEM_TYPES:
        raise _refuse_request(f"input[{index}] is not a message, function_call or function_call_output")
    match item["type"]:
        case "function_call":
            if not all(_nonempty(item.get(field)) for field in ("call_id", "name")) or not isinstance(
                item.get("arguments"), str
            ):
                raise _refuse_request(f"input[{index}] function_call needs call_id, name and string arguments")
        case "function_call_output":
            if not _nonempty(item.get("call_id")) or not isinstance(item.get("output"), str):
                raise _refuse_request(f"input[{index}] function_call_output needs call_id and string output")
    return item


def _tool(index: int, tool: object) -> Mapping[str, object]:
    if (
        not isinstance(tool, Mapping)
        or tool.get("type") != "function"
        or not _nonempty(tool.get("name"))
        or not isinstance(tool.get("description"), str)
        or not isinstance(tool.get("parameters"), Mapping)
        or tool.get("strict") is not True
    ):
        raise _refuse_request(f"tools[{index}] is not a strict function tool")
    return tool


def step_body(step: Mapping[str, object], *, stream: bool, effort: str | None = None) -> dict[str, object]:
    """The `/v1/responses` body for one step frame. Byte-identical across replays.

    `effort` is the admitted offer's reasoning effort on a catalog-bound Gateway session,
    which must repeat it (Gateway `validate_choice`); hosted Shoal sessions pass None.
    """
    if effort is not None and effort not in GATEWAY_EFFORTS:
        raise _refuse_request(f"effort {effort!r} is not a Gateway effort")
    if step.get("version") != STEP_FRAME_VERSION or step.get("kind") != "step":
        raise _refuse_request("frame is not version 3 kind step")
    if step.get("provider") != STEP_MODEL:
        raise _refuse_request(f"provider is not {STEP_MODEL}")
    try:
        role = StepRole(step.get("role"))
    except ValueError as error:
        raise _refuse_request("role is not core, side or delegate") from error
    if not _nonempty(step.get("identity")):
        raise _refuse_request("identity is empty")
    index = step.get("step")
    if type(index) is not int or index < 0:
        raise _refuse_request("step is not an unsigned integer")
    if not isinstance(step.get("instructions"), str):
        raise _refuse_request("instructions is not a string")
    items = step.get("input")
    if not isinstance(items, list) or not items:
        raise _refuse_request("input is not a non-empty list")
    tools = step.get("tools", [])
    if not isinstance(tools, list):
        raise _refuse_request("tools is not a list")
    tool_choice = step.get("tool_choice", "auto" if role.uses_tools else "none")
    if role.uses_tools:
        if tool_choice != "auto":
            raise _refuse_request(f"{role} steps use tool_choice auto")
    # SYN-6425: a side step carries its effective tool set (class grant intersected with the
    # agent's profile `tools`). Tools go with tool_choice auto, no tools with none; a forced
    # tool_choice, or auto over an empty set, is refused.
    elif tool_choice not in ("auto", "none"):
        raise _refuse_request("side steps use tool_choice auto or none, never a forced tool")
    elif (tool_choice == "auto") != bool(tools):
        raise _refuse_request("side steps use tool_choice auto with tools and none without")
    if step.get("parallel_tool_calls", False) is not False:
        raise _refuse_request("parallel_tool_calls must be false")
    limit = step.get("max_output_tokens", role.output_limit)
    if limit != role.output_limit:
        raise _refuse_request(f"max_output_tokens for {role} is {role.output_limit}, not {limit!r}")
    body: dict[str, object] = {
        "model": STEP_MODEL,
        "instructions": step["instructions"],
        "input": [dict(_input_item(i, item)) for i, item in enumerate(items)],
        "tools": [dict(_tool(i, tool)) for i, tool in enumerate(tools)],
        "tool_choice": tool_choice,
        "parallel_tool_calls": False,
        "max_output_tokens": role.output_limit,
        "prompt_cache_key": step_conversation_key(step["identity"], role),
        "stream": stream,
    }
    if _offers_tools(role, step):
        body["max_tool_calls"] = MAX_TOOL_CALLS
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    return body


def _offers_tools(role: StepRole, step: Mapping[str, object]) -> bool:
    """Core and Delegate steps always use tools; a side step only when it carries some."""
    return role.uses_tools or bool(step.get("tools"))


def function_calls(result: Mapping[str, object], *, tools_enabled: bool) -> list[FunctionCall]:
    """Strictly parse `function_call` output items. Unknown names pass: Rust settles them `unknown_tool`."""
    calls: list[FunctionCall] = []
    seen: set[str] = set()
    for index, item in enumerate(result["output"]):
        if not isinstance(item, Mapping) or item.get("type") != "function_call":
            continue
        fields = {field: item.get(field) for field in ("id", "call_id", "name", "arguments")}
        missing = [field for field, value in fields.items() if not _nonempty(value)]
        if missing:
            raise StepInvalid(
                StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] lacks string {', '.join(missing)}"
            )
        if item.get("status", "completed") != "completed":
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] status {item.get('status')!r}")
        try:
            arguments = json.loads(fields["arguments"])
        except ValueError as error:
            raise StepInvalid(
                StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] arguments are not JSON"
            ) from error
        if not isinstance(arguments, dict):
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] arguments are not an object")
        if fields["call_id"] in seen:
            raise StepInvalid(StepInvalidCode.MALFORMED_FUNCTION_CALL, f"output[{index}] repeats call_id")
        seen.add(fields["call_id"])
        calls.append(FunctionCall(fields["id"], fields["call_id"], fields["name"], fields["arguments"]))
    if calls and not tools_enabled:
        raise StepInvalid(StepInvalidCode.FUNCTION_CALL_BUDGET_EXCEEDED, "function call on a step without tools")
    if len(calls) > MAX_TOOL_CALLS:
        raise StepInvalid(
            StepInvalidCode.FUNCTION_CALL_BUDGET_EXCEEDED, f"{len(calls)} calls exceed max_tool_calls {MAX_TOOL_CALLS}"
        )
    return calls


def step_messages(result: Mapping[str, object]) -> list[dict[str, object]]:
    """Text parts with content. Inkling opens an empty `message` beside every function call;
    it carries nothing, so it is not a message. `reasoning` items are never messages."""
    return [message for message in output_messages(result) if message["text"]]


def request_step(
    step,
    *,
    origin,
    token,
    organization,
    fixture,
    opener,
    on_event=None,
    checkpoint=None,
    effort=None,
):
    """One stateless step. Returns the step receipt fields; the adapter never runs a tool."""
    from .provider_frames import AdapterBudgets

    budgets = AdapterBudgets.resolve(step)
    body = step_body(step, stream=on_event is not None, effort=effort)
    role = StepRole(step["role"])
    key = step_idempotency_key(step["identity"], step["step"])
    result = _post(
        body,
        budget_resend_key(key, step.get("budget_resend")),
        origin=origin,
        token=token,
        opener=opener,
        budgets=budgets,
        on_delta=None,
        on_event=on_event,
    )
    served = _served(result, organization=organization, checkpoint=checkpoint)
    messages = step_messages(result)
    calls = function_calls(result, tools_enabled=_offers_tools(role, step))
    if not messages and not calls:
        raise StepInvalid(StepInvalidCode.EMPTY_STEP_OUTPUT, "response carried no text and no function call")
    return {
        "provider": STEP_MODEL,
        "organization": organization,
        "request_idempotency_key": key,
        **served,
        "turn": result["id"],
        "step": step["step"],
        "messages": messages,
        "function_calls": calls,
        "usage": result.get("usage"),
        "fixture": fixture,
        "history_verified": False,
    }
