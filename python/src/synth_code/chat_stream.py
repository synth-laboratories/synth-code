"""A streamed Chat Completions answer, put together into the reply that an unstreamed one is.

An engine on this machine can read a long prompt for minutes and write slowly. The stream shows the text as it
comes, and each piece tells the runtime that the model still works.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping

from . import shoal

__all__ = ["joined_reply"]

OnEvent = Callable[[Mapping[str, object]], None]


def _pieces(lines: Iterable[bytes], limit: int) -> Iterable[Mapping[str, object] | None]:
    """Each JSON piece, then None for the end mark. Comments keep the connection alive."""
    read = 0
    for line in lines:
        read += len(line)
        if read > limit:
            raise shoal.ShoalError("response_too_large", detail="stream")
        if not line.startswith(b"data:"):
            continue
        data = line.removeprefix(b"data:").strip()
        if data == b"[DONE]":
            yield None
            return
        try:
            piece = json.loads(data)
        except ValueError as error:
            raise shoal.ShoalError("invalid_response", detail="a piece of the stream is not JSON") from error
        if not isinstance(piece, Mapping):
            raise shoal.ShoalError("invalid_response", detail="a piece of the stream is not an object")
        yield piece


def _add_calls(calls: dict[int, dict[str, object]], pieces: object) -> None:
    for piece in pieces if isinstance(pieces, list) else ():
        if not isinstance(piece, Mapping) or type(piece.get("index")) is not int:
            raise shoal.ShoalError("invalid_response", detail="a streamed call has no index")
        call = calls.setdefault(piece["index"], {"id": None, "function": {"name": None, "arguments": ""}})
        function, said = call["function"], piece.get("function")
        call["id"] = call["id"] or piece.get("id")
        if isinstance(said, Mapping):
            function["name"] = function["name"] or said.get("name")
            if isinstance(said.get("arguments"), str):
                function["arguments"] += said["arguments"]


def _one_stop(pieces: list[Mapping[str, object]], model: str) -> bool:
    """Require the local engine's complete role, stop and usage sequence before discarding any fields."""
    if len(pieces) != 3:
        return False
    first, last, footer = pieces
    identity = first.get("id")
    if not isinstance(identity, str) or not identity:
        return False
    for part in pieces:
        if (
            part.get("object") != "chat.completion.chunk" or part.get("model") != model
            or part.get("id") != identity or set(part) - {"id", "object", "created", "model", "choices", "usage"}
        ):
            return False
    if first.get("choices") != [{"index": 0, "delta": {"role": "assistant"}}]:
        return False
    if last.get("choices") != [{"index": 0, "delta": {}, "finish_reason": "stop"}]:
        return False
    if any(type(part["choices"][0]["index"]) is not int or "usage" in part for part in (first, last)):
        return False
    usage = footer.get("usage")
    if footer.get("choices") != [] or not isinstance(usage, Mapping):
        return False
    prompt, output, total = (usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
    details = usage.get("completion_tokens_details", {})
    if not isinstance(details, Mapping):
        return False
    reasoning = details.get("reasoning_tokens", 0)
    return (
        all(type(count) is int for count in (prompt, output, total, reasoning))
        and prompt > 0 and output == 1 and total == prompt + output and 0 <= reasoning <= output
    )


def joined_reply(
    lines: Iterable[bytes], identity: str, *, limit: int, on_event: OnEvent | None,
    error_code: str = "on_device_failed", stop_model: str | None = None,
) -> dict[str, object]:
    """The whole reply under IDENTITY. A stream without a finish and its end mark is a broken connection."""
    tell = on_event or (lambda _event: None)
    text: list[str] = []
    calls: dict[int, dict[str, object]] = {}
    finish: object = None
    usage: object = None
    ended = False
    candidate = [] if stop_model is not None else None
    for piece in _pieces(lines, limit):
        if piece is None:
            ended = True
            break
        if piece.get("error") is not None:
            # The peer may echo request content in an error object. Never forward that payload.
            fault = shoal.ShoalError(error_code, detail="the model stopped during its answer")
            fault.response_started = True
            raise fault
        if candidate is not None:
            if len(candidate) == 3:
                candidate = None
            else:
                candidate.append(piece)
        usage = piece.get("usage") or usage
        choices = piece.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
        delta = choice.get("delta")
        delta = delta if isinstance(delta, Mapping) else {}
        finish = choice.get("finish_reason") or finish
        parts = delta.get("tool_calls")
        _add_calls(calls, parts)
        # Chat call ids and indices are assembled here. Do not inject partial calls into Responses.
        if isinstance(parts, list) and any(
            isinstance(fn := part.get("function"), Mapping) and any(
                isinstance(fn.get(key), str) and fn[key] for key in ("name", "arguments")
            )
            for part in parts
        ):
            tell({"type": "synth_code.chat_tool_delta"})
        said = delta.get("content")
        if isinstance(said, str) and said:
            text.append(said)
            tell({"type": "response.output_text.delta", "item_id": f"{identity}:text", "content_index": 0, "delta": said})
        else:
            thought = delta.get("reasoning_content")
            tell({"type": "response.reasoning_text.delta", "delta": thought if isinstance(thought, str) else ""})
    if not ended or finish is None:
        raise ConnectionError("the model stream ended before the answer was complete")
    if finish == "length":
        fault = shoal.ShoalError("incomplete_response", detail="max_output_tokens")
        fault.response_started = True
        raise fault
    message = {"content": "".join(text) or None, "tool_calls": [calls[index] for index in sorted(calls)]}
    reply = {"id": identity, "choices": [{"message": message, "finish_reason": finish}], "usage": usage}
    if stop_model is not None and candidate is not None and _one_stop(candidate, stop_model):
        reply["one_stop"] = True
    return reply
