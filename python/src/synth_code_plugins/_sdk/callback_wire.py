"""Typed result frames for the fixture callback process boundary."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import cast

from .contracts import MAX_CONTEXT_CHARS, Health, Refusal, RefusalCode
from .surfaces import ContextSnapshot, RenderedView

__all__ = (
    "MAX_RENDER_LINE_CHARS",
    "MAX_RENDER_ROWS",
    "MAX_RESULT_BYTES",
    "CallbackRequest",
    "CallbackWireError",
    "decode_result",
    "encode_result",
)

MAX_RENDER_ROWS = 256
MAX_RENDER_LINE_CHARS = 4096
MAX_RESULT_BYTES = 5 * 1024 * 1024

_VERSION = 1
_MAX_DIAGNOSTIC_CHARS = 4096
_MIN_DIAGNOSTIC_INTEGER = -(1 << 63)
_MAX_DIAGNOSTIC_INTEGER = (1 << 63) - 1
# Skip quoted strings when counting structure so valid rendered text cannot
# exhaust the parser budget by including JSON punctuation.
_STRUCTURE = re.compile(rb'\\.|["\[\]{},:]', re.DOTALL)
_CHILD_REFUSAL_CODES = frozenset({RefusalCode.CALLBACK_FAILED, RefusalCode.OUTPUT_INVALID})

Result = ContextSnapshot | RenderedView | Refusal


@dataclass(frozen=True, slots=True)
class CallbackRequest:
    request_id: str
    plugin: str
    subject: str
    result_type: type[ContextSnapshot | RenderedView]
    source_ids: tuple[str, ...]


class CallbackWireError(ValueError):
    """A frame exceeded a quota or violated its declared callback contract."""


def encode_result(request: CallbackRequest, result: Result) -> bytes:
    if type(result) is Refusal:
        if result.plugin != request.plugin or result.subject != request.subject:
            raise CallbackWireError("refusal does not match the callback")
        if type(result.code) is not RefusalCode or result.code not in _CHILD_REFUSAL_CODES:
            raise CallbackWireError("callback refusal code is outside child authority")
        kind = "refusal"
        payload = {
            "code": result.code.value,
            "detail": _text(result.detail, _MAX_DIAGNOSTIC_CHARS),
            "expected": _diagnostic(result.expected),
            "actual": _diagnostic(result.actual),
        }
    elif isinstance(result, ContextSnapshot) and request.result_type is ContextSnapshot:
        kind = "context"
        payload = {"text": result.text, "health": result.health.value}
    elif isinstance(result, RenderedView) and request.result_type is RenderedView:
        kind = "render"
        payload = {
            "lines": result.lines,
            "health": [(key, health.value) for key, health in result.health],
        }
    else:
        raise CallbackWireError("unexpected callback result type")

    try:
        data = json.dumps(
            {
                "version": _VERSION,
                "request": request.request_id,
                "kind": kind,
                "payload": payload,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise CallbackWireError("callback output is not JSON serializable") from error
    if len(data) > MAX_RESULT_BYTES:
        raise CallbackWireError("callback output exceeds its byte budget")
    return data


def decode_result(request: CallbackRequest, data: bytes | bytearray) -> Result:
    if len(data) > MAX_RESULT_BYTES:
        raise CallbackWireError("callback output exceeds its byte budget")
    _check_structure(data, len(request.source_ids))
    try:
        raw: object = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_int=_integer,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except CallbackWireError:
        raise
    except (ValueError, RecursionError) as error:
        raise CallbackWireError("invalid callback JSON") from error

    frame = _object(raw, "version", "request", "kind", "payload")
    if type(frame["version"]) is not int or frame["version"] != _VERSION:
        raise CallbackWireError("unexpected callback wire version")
    if type(frame["request"]) is not str or frame["request"] != request.request_id:
        raise CallbackWireError("callback result does not match its request")

    kind = frame["kind"]
    if kind == "refusal":
        return _refusal(request, frame["payload"])
    if kind == "context" and request.result_type is ContextSnapshot:
        payload = _object(frame["payload"], "text", "health")
        return ContextSnapshot(
            _text(payload["text"], MAX_CONTEXT_CHARS), _health(payload["health"])
        )
    if kind == "render" and request.result_type is RenderedView:
        return _rendered_view(request, frame["payload"])
    raise CallbackWireError("unexpected callback result kind")


def _check_structure(data: bytes | bytearray, source_count: int) -> None:
    # The deepest allowed object is an envelope containing a render payload,
    # its health array and one [source, health] pair.
    depth = 0
    tokens = 0
    in_string = False
    max_tokens = 32 + MAX_RENDER_ROWS + 4 * source_count
    for match in _STRUCTURE.finditer(data):
        token = data[match.start()]
        if token == ord('"'):
            in_string = not in_string
            continue
        if in_string or token == ord("\\"):
            continue
        tokens += 1
        if token in (ord("{"), ord("[")):
            depth += 1
        elif token in (ord("}"), ord("]")):
            depth -= 1
        if depth < 0 or depth > 4 or tokens > max_tokens:
            raise CallbackWireError("callback frame exceeds its structure budget")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise CallbackWireError("duplicate callback field")
    return fields


def _integer(raw: str) -> int:
    if len(raw) > 20:
        raise CallbackWireError("callback integer exceeds its budget")
    value = int(raw)
    if not _MIN_DIAGNOSTIC_INTEGER <= value <= _MAX_DIAGNOSTIC_INTEGER:
        raise CallbackWireError("callback integer exceeds its budget")
    return value


def _reject_number(_raw: str) -> int:
    raise CallbackWireError("callback frame requires bounded integers")


def _object(value: object, *keys: str) -> dict[str, object]:
    if type(value) is not dict:
        raise CallbackWireError("callback object required")
    fields = cast(dict[str, object], value)
    if fields.keys() != set(keys):
        raise CallbackWireError("unexpected callback fields")
    return fields


def _text(value: object, maximum: int) -> str:
    if type(value) is not str or len(value) > maximum or (value and not value.isprintable()):
        raise CallbackWireError("callback text exceeds its type or display budget")
    return value


def _health(value: object) -> Health:
    try:
        return Health(_text(value, _MAX_DIAGNOSTIC_CHARS))
    except ValueError as error:
        raise CallbackWireError("unknown callback health") from error


def _rendered_view(request: CallbackRequest, value: object) -> RenderedView:
    payload = _object(value, "lines", "health")
    lines, health = payload["lines"], payload["health"]
    if type(lines) is not list or len(lines) > MAX_RENDER_ROWS:
        raise CallbackWireError("callback render exceeds its row budget")
    if type(health) is not list or len(health) != len(request.source_ids):
        raise CallbackWireError("callback health does not match requested sources")
    source_health: list[tuple[str, Health]] = []
    for source_id, pair in zip(request.source_ids, health, strict=True):
        if type(pair) is not list or len(pair) != 2 or pair[0] != source_id:
            raise CallbackWireError("callback health does not match requested sources")
        source_health.append((source_id, _health(pair[1])))
    return RenderedView(
        tuple(_text(line, MAX_RENDER_LINE_CHARS) for line in lines),
        tuple(source_health),
    )


def _refusal(request: CallbackRequest, value: object) -> Refusal:
    payload = _object(value, "code", "detail", "expected", "actual")
    try:
        code = RefusalCode(_text(payload["code"], _MAX_DIAGNOSTIC_CHARS))
    except ValueError as error:
        raise CallbackWireError("unknown callback refusal code") from error
    if code not in _CHILD_REFUSAL_CODES:
        raise CallbackWireError("callback refusal code is outside child authority")
    return Refusal(
        code,
        request.plugin,
        request.subject,
        _text(payload["detail"], _MAX_DIAGNOSTIC_CHARS),
        _diagnostic(payload["expected"]),
        _diagnostic(payload["actual"]),
    )


def _diagnostic(value: object) -> str | int | None:
    if value is None:
        return None
    if type(value) is int:
        if not _MIN_DIAGNOSTIC_INTEGER <= value <= _MAX_DIAGNOSTIC_INTEGER:
            raise CallbackWireError("callback integer exceeds its budget")
        return value
    return _text(value, _MAX_DIAGNOSTIC_CHARS)
