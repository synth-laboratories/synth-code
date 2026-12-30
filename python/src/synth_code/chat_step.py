"""One stateless model step over OpenAI Chat Completions, for the accounts that a stored key opens.

The step frame is checked and shaped by `shoal.step_body`, translated here, and the reply is translated back to
the Responses shape, so one decoder reads every provider's answer. The key is read for each step and goes to the
account's own address alone: `shoal.opener` refuses every redirect. No key is in an error, a receipt or a log.
"""

from __future__ import annotations

import errno
import json
import socket
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.client import HTTPException
from typing import Final
from urllib import error, request

from . import shoal
from .accounting import UnreportedReason
from .agent_accounts import AgentAccount
from .chat_arguments import read_arguments
from .chat_stream import joined_reply
from .limits import LIMITS
from .provider_frames import AdapterBudgets
from .provider_problem import TRANSIENT, ProviderProblem
from .provider_resend import until_answered

__all__ = ["chat_body", "infer_step", "request_step"]

KEY_MISSING: Final = "agent_key_missing"
KEY_REFUSED: Final = "agent_key_refused"
UNREACHABLE: Final = "service_unreachable"
_NO_ROUTE: Final = frozenset({errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH})
_ROLES: Final = {"developer": "system", "system": "system", "user": "user", "assistant": "assistant"}


def _refuse(cause: str) -> shoal.StepInvalid:
    return shoal.StepInvalid(shoal.StepInvalidCode.STEP_REQUEST_INVALID, cause)


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise _refuse("a message has no text")
    parts = [part.get("text") if isinstance(part, Mapping) else None for part in content]
    if not all(isinstance(part, str) for part in parts):
        raise _refuse("this route takes text only")
    return "\n".join(parts)


def _messages(instructions: str, items: Sequence[Mapping[str, object]]) -> Iterator[dict[str, object]]:
    """Calls that follow each other are one assistant message, as the endpoint expects their results after it."""
    if instructions:
        yield {"role": "system", "content": instructions}
    calls: list[dict[str, object]] = []
    for item in items:
        if item["type"] == "function_call":
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
            continue
        if calls:
            yield {"role": "assistant", "content": None, "tool_calls": calls}
            calls = []
        if item["type"] == "function_call_output":
            yield {"role": "tool", "tool_call_id": item["call_id"], "content": _text(item["output"])}
        else:
            yield {"role": _ROLES[str(item["role"])], "content": _text(item["content"])}
    if calls:
        yield {"role": "assistant", "content": None, "tool_calls": calls}


def _tool(tool: Mapping[str, object]) -> dict[str, object]:
    return {"type": "function", "function": {name: tool[name] for name in ("name", "description", "parameters")
                                             if name in tool}}


def chat_body(account: AgentAccount, step: Mapping[str, object], *, stream: bool = False) -> dict[str, object]:
    """The request for one step frame. Byte-identical across replays."""
    if step.get("provider") != account.provider:
        raise _refuse(f"provider is not {account.provider}")
    model = step.get("model") or account.models.default_model
    if not isinstance(model, str) or not model.isprintable():
        raise _refuse("model is not a model id")
    if step.get("version") == 4 or "advisor_ceiling_micros" in step:
        raise _refuse("a spending limit needs a metered route")
    effort = step.get("effort")
    if effort is not None and effort not in account.models.efforts.levels:
        raise _refuse(f"effort {effort!r} is not supported by {account.provider}")
    if step.get("effort_update") is not None:
        raise _refuse(f"effort_update is not verified on {account.provider}")
    checked = shoal.step_body({**step, "provider": shoal.STEP_MODEL, "model": shoal.STEP_MODEL}, stream=stream)
    body: dict[str, object] = {
        "model": model,
        "messages": list(_messages(checked["instructions"], checked["input"])),
        "max_tokens": checked["max_output_tokens"],
        "stream": stream,
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    if effort is not None:
        body["reasoning_effort"] = effort
    if checked["tools"] and checked["tool_choice"] != "none":
        body |= {"tools": [_tool(tool) for tool in checked["tools"]], "tool_choice": checked["tool_choice"]}
    return body


def _decoded(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except ValueError:  # an error page of a proxy, or a body that was cut: the caller names what is missing
        return None


def _refusal(answer: error.HTTPError, account: AgentAccount, key: str) -> shoal.ShoalError:
    payload = _decoded(shoal.without_credential(answer.read(LIMITS.account_http_response_bytes_max), key))
    problem = ProviderProblem.from_http_body(payload, status=answer.code)
    code = problem.code or f"http_{answer.code}"
    if answer.code == 401:
        code = KEY_REFUSED
    elif answer.code == 429 and problem.code is None:
        code = "rate_limit_exceeded"
    return shoal.ShoalError(code, status=answer.code, detail=problem.message or account.label,
                            retry_after=shoal._refusal_retry_after(payload, answer.headers))


def _never_connected(cause: object) -> bool:
    """Whether the network failed before a connection stood, as after a sleep of the machine: nothing was sent."""
    return isinstance(cause, (socket.gaierror, ConnectionRefusedError)) or (
        isinstance(cause, OSError) and cause.errno in _NO_ROUTE)


def _may_pass_later(refusal: shoal.ShoalError) -> bool:
    """A rate limit or a full service, in its own words or by its status, or no connection. No model ran."""
    from .provider_fault import explained

    return refusal.code in TRANSIENT or refusal.code == UNREACHABLE or (
        refusal.status == 429 and not explained(refusal.code))


def _post(
    account: AgentAccount, payload: bytes, key: str, *, opener: request.OpenerDirector,
    budgets: AdapterBudgets, identity: str, on_event: Callable[[Mapping[str, object]], None] | None,
) -> tuple[Mapping[str, object], bool]:
    accept = "text/event-stream, application/json" if on_event is not None else "application/json"
    call = request.Request(
        f"{account.origin}/chat/completions", data=payload, method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": accept},
    )
    connected = False
    try:
        with opener.open(call, timeout=shoal.SOCKET_IDLE_TIMEOUT_SECONDS) as answer:
            connected = True
            headers = getattr(answer, "headers", None)
            content_type = headers.get("Content-Type", "") if headers is not None else ""
            if content_type.partition(";")[0].strip().lower() == "text/event-stream":
                reply = joined_reply(answer, identity, limit=budgets.adapter_stdout_bytes,
                                     on_event=on_event, error_code="incomplete_stream")
                return reply, True
            raw = answer.read(budgets.adapter_stdout_bytes + 1)
    except error.HTTPError as refused:
        with refused:
            raise _refusal(refused, account, key) from refused
    except error.URLError as failed:
        if isinstance(failed.reason, TimeoutError):
            raise TimeoutError(f"{account.label} did not answer in time") from failed
        if not connected and _never_connected(failed.reason):
            raise shoal.ShoalError(UNREACHABLE, detail=account.label) from failed
        raise
    except HTTPException as cut:
        raise ConnectionError(f"{account.label} answer cut") from cut
    if len(raw) > budgets.adapter_stdout_bytes:
        raise shoal.ShoalError("response_too_large", detail=account.label)
    reply = _decoded(raw)
    if not isinstance(reply, Mapping):
        raise shoal.ShoalError("invalid_response", detail=f"{account.label} answer is not a JSON object")
    return reply, False


def _message(reply: Mapping[str, object]) -> Mapping[str, object]:
    choices = reply.get("choices")
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, Mapping) else None
    if not isinstance(message, Mapping):
        raise shoal.ShoalError("invalid_response", detail="no message in the answer")
    if first.get("finish_reason") == "length":
        raise shoal.ShoalError("incomplete_response", detail="max_output_tokens")
    return message


def _schemas(tools: object) -> dict[object, object]:
    return {tool["name"]: tool.get("parameters") for tool in tools if "name" in tool} if isinstance(tools, list) else {}


def _as_responses(reply: Mapping[str, object], step_key: str, schemas: Mapping[object, object]) -> dict[str, object]:
    """The reply in the shape that `shoal.step_messages` and `shoal.function_calls` read."""
    message, turn = _message(reply), reply.get("id")
    turn = turn if isinstance(turn, str) and turn and turn.isprintable() else f"chat_{step_key}"
    output: list[dict[str, object]] = []
    if isinstance(text := message.get("content"), str):
        output.append({"id": f"{turn}:text", "type": "message", "content": [{"type": "output_text", "text": text}]})
    calls = message.get("tool_calls") or []
    if not isinstance(calls, list):
        raise shoal.ShoalError("invalid_response", detail="tool_calls is not a list")
    for index, call in enumerate(calls):
        named = call.get("function") if isinstance(call, Mapping) else None
        found = named if isinstance(named, Mapping) else {}
        name = found.get("name")
        schema = schemas.get(name) if isinstance(name, str) else None
        output.append({"id": f"{turn}:call:{index}", "type": "function_call",
                       "call_id": call.get("id") if isinstance(call, Mapping) else None,
                       "name": name, "arguments": read_arguments(found.get("arguments"), schema)})
    return {"id": turn, "output": output}


def _count(source: Mapping[str, object], name: str) -> int | None:
    value = source.get(name)
    return value if type(value) is int and value >= 0 else None


def _usage(raw: object) -> dict[str, object] | None:
    """Only what was reported, under the names of the Responses API. A missing count stays missing."""
    if not isinstance(raw, Mapping):
        return None
    names = {"input_tokens": "prompt_tokens", "output_tokens": "completion_tokens", "total_tokens": "total_tokens"}
    counts: dict[str, object] = {ours: count for ours, theirs in names.items()
                                 if (count := _count(raw, theirs)) is not None}
    for ours, theirs, part in (("input_tokens_details", "prompt_tokens_details", "cached_tokens"),
                               ("output_tokens_details", "completion_tokens_details", "reasoning_tokens")):
        details = raw.get(theirs)
        if isinstance(details, Mapping) and (count := _count(details, part)) is not None:
            counts[ours] = {part: count}
    return counts or None


def request_step(
    account: AgentAccount, step: Mapping[str, object], key: str, *,
    on_event: Callable[[Mapping[str, object]], None] | None = None, opener: request.OpenerDirector | None = None,
    clock: Callable[[], float] | None = None, sleep: Callable[[float], None] | None = None,
) -> dict[str, object]:
    """Run one step with KEY at the account's address."""
    stream_events = on_event if step.get("stream") is not False else None
    body = chat_body(account, step, stream=stream_events is not None)
    role = shoal.StepRole(step["role"])
    step_key = shoal.step_idempotency_key(step["identity"], step["step"])
    budgets = AdapterBudgets.resolve(step)
    payload = shoal.ready_body(json.dumps(body, ensure_ascii=False).encode(), on_event)
    reply, streamed = until_answered(
        lambda: _post(account, payload, key, opener=opener or shoal.opener(), budgets=budgets,
                      identity=f"chat_{step_key}", on_event=stream_events),
        again=_may_pass_later, on_event=on_event, clock=clock, sleep=sleep,
    )
    result = _as_responses(reply, step_key, _schemas(step.get("tools")))
    messages = shoal.step_messages(result)
    calls = shoal.function_calls(result, tools_enabled=shoal.offers_tools(role, step))
    if not messages and not calls and not shoal.empty_output_allowed(step):
        code = shoal.StepInvalidCode.EMPTY_STEP_OUTPUT
        raise shoal.StepInvalid(code, "response carried no text and no function call")
    for message in messages if on_event is not None and not streamed else ():
        on_event({"type": "response.output_text.delta", "item_id": message["item"],
                  "content_index": message["content_index"], "delta": message["text"]})
    return {
        "provider": account.provider,
        "organization": None,
        "request_idempotency_key": step_key,
        "shoal_receipt_id": None,
        "accounting": {
            "usage_record": {"status": "unreported", "reason": UnreportedReason.BILLED_BY_PROVIDER.value},
            "funding_source": {"status": "reported", "value": "byok"},
        },
        "pricing": None,
        "model": body["model"],
        "checkpoint": None,
        "turn": result["id"],
        "step": step["step"],
        "messages": messages,
        "function_calls": calls,
        "usage": _usage(reply.get("usage")),
        "fixture": False,
        "history_verified": False,
    }


def infer_step(
    account: AgentAccount, step: Mapping[str, object], *,
    on_event: Callable[[Mapping[str, object]], None] | None = None, opener: request.OpenerDirector | None = None,
) -> dict[str, object]:
    """One step with the key that the person switched on. Without it nothing is sent."""
    from .notebook_agent_keys import AgentKeyRefused, agent_key

    try:
        key = agent_key(account)
    except AgentKeyRefused as refused:
        raise shoal.ShoalError(KEY_MISSING, stage="admission", detail=str(refused)) from refused
    return request_step(account, step, key.secret, on_event=on_event, opener=opener)
