"""One admitted Responses turn using a pre-scoped customer session."""

from __future__ import annotations

import hashlib
import json
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from urllib import error, parse, request

import certifi

from .accounting import receipt_accounting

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
    "request_step",
    "request_turn",
    "step_body",
    "step_idempotency_key",
    "step_messages",
    "tls_context",
]

# The runtime owns the total adapter deadline. Let a queued response stay quiet
# on the socket longer than a short connect-style timeout would allow.
SOCKET_IDLE_TIMEOUT_SECONDS = 90


class ShoalError(RuntimeError):
    def __init__(self, code: str, *, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(
            f"Shoal HTTP {status}: {code}"
            if status is not None
            else f"Shoal failed: {code}"
        )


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


def response_body(response, on_delta, on_event, *, line_bytes, stream_bytes):
    if response.headers.get_content_type() != "text/event-stream":
        body = response.read(line_bytes + 1)
        if len(body) > line_bytes:
            raise ValueError("Response exceeded byte limit")
        return json.loads(body)
    size = 0
    event_size = 0
    pieces = []

    def consume():
        event = json.loads(b"\n".join(pieces))
        kind = event.get("type")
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


def infer_turn(turn, on_delta=None, *, on_event=None):
    from .edition import beta_env

    origin, token, organization, fixture = _endpoint()
    return request_turn(
        turn,
        origin=origin,
        token=token,
        organization=organization,
        fixture=fixture,
        output_limit=160 if turn.get("role", "side") == "side" else 2048,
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
):
    from .provider_frames import AdapterBudgets

    budgets = AdapterBudgets.resolve(turn)
    data = {
        "model": "inkling-2-mini",
        "input": turn["context"],
        "max_output_tokens": output_limit,
        "stream": on_delta is not None or on_event is not None,
    }
    key = hashlib.sha256(turn["identity"].encode()).hexdigest()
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


def _post(data, key, *, origin, token, opener, budgets, on_delta, on_event):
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
            result = response_body(
                response,
                on_delta,
                on_event,
                line_bytes=budgets.provider_line_bytes,
                stream_bytes=budgets.adapter_stdout_bytes,
            )
    except error.HTTPError as exc:
        try:
            payload = json.loads(exc.read(4096))
        except (OSError, ValueError) as decode_error:
            raise ShoalError(
                "invalid_http_error_body", status=exc.code
            ) from decode_error
        problem = payload.get("error") if isinstance(payload, dict) else None
        code = problem.get("code") if isinstance(problem, dict) else None
        raise ShoalError(
            code if isinstance(code, str) else "untyped_http_error", status=exc.code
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
MAX_TOOL_CALLS = 8
# Function-call arguments may carry up to 24 KiB of file content plus JSON escaping.
TOOL_OUTPUT_TOKENS = 12288
SIDE_OUTPUT_TOKENS = 160
INPUT_ITEM_TYPES = frozenset({"message", "function_call", "function_call_output"})


class StepRole(StrEnum):
    CORE = "core"
    SIDE = "side"
    DELEGATE = "delegate"

    @property
    def output_limit(self) -> int:
        return SIDE_OUTPUT_TOKENS if self is StepRole.SIDE else TOOL_OUTPUT_TOKENS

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


def step_idempotency_key(identity: str, step: int) -> str:
    """`sha256(identity + "\x1f" + step)`: one key per step, stable across replays."""
    return hashlib.sha256(f"{identity}\x1f{step}".encode()).hexdigest()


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


def step_body(step: Mapping[str, object], *, stream: bool) -> dict[str, object]:
    """The `/v1/responses` body for one step frame. Byte-identical across replays."""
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
    elif tools or tool_choice != "none":
        raise _refuse_request("side steps carry no tools and tool_choice none")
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
        "stream": stream,
    }
    if role.uses_tools:
        body["max_tool_calls"] = MAX_TOOL_CALLS
    return body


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
):
    """One stateless step. Returns the step receipt fields; the adapter never runs a tool."""
    from .provider_frames import AdapterBudgets

    budgets = AdapterBudgets.resolve(step)
    body = step_body(step, stream=on_event is not None)
    role = StepRole(step["role"])
    key = step_idempotency_key(step["identity"], step["step"])
    result = _post(
        body,
        key,
        origin=origin,
        token=token,
        opener=opener,
        budgets=budgets,
        on_delta=None,
        on_event=on_event,
    )
    served = _served(result, organization=organization, checkpoint=checkpoint)
    messages = step_messages(result)
    calls = function_calls(result, tools_enabled=role.uses_tools)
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
