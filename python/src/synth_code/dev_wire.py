"""Bounded subscription diagnostics for the existing per-step adapter stderr log."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections.abc import Callable, Mapping
from time import monotonic_ns
from typing import Any

__all__ = ["MARKER", "observe", "tag"]

MARKER = "synth.wire.v1 "
_TAIL_ITEMS = 8


def tag(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _shape(body: Mapping[str, Any]) -> dict[str, Any]:
    # Preserve wire field order. Salt cumulative prefixes so no individual message
    # or tool output is independently fingerprinted.
    salt = body["prompt_cache_key"]
    fields = {
        field: tag(salt + json.dumps(body[field]))
        for field in (
            "model",
            "instructions",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
        )
    }
    fields["reasoning"] = tag(salt + json.dumps(body.get("reasoning")))
    fields["conversation"] = tag(salt)
    items = body["input"]
    prefix = hashlib.sha256(salt.encode())
    tail = {}
    for index, item in enumerate(items, 1):
        prefix.update(json.dumps(item).encode())
        prefix.update(b"\n")
        if index >= len(items) - _TAIL_ITEMS:
            tail[str(index)] = prefix.hexdigest()[:32]
    return {"fields": fields, "items": len(items), "prefix": tail}


def observe(
    send: Callable[..., Mapping[str, Any]],
    step_key: str,
    body: Mapping[str, Any],
    **options: Any,
) -> Mapping[str, Any]:
    """Trace only successful calls. Never send diagnostics or headers to the model."""
    if os.environ.get("SYNTH_CODE_DEV_TRACE") != "1":
        return send(body, **options)
    shape = _shape(body)
    first_delta = None
    downstream = options["on_event"]

    def progress(event: object) -> None:
        nonlocal first_delta
        if (
            first_delta is None
            and isinstance(event, Mapping)
            and event.get("type")
            in (
                "response.output_text.delta",
                "response.function_call_arguments.delta",
            )
        ):
            first_delta = (monotonic_ns() - start) // 1_000_000
        if downstream is not None:
            downstream(event)

    options["on_event"] = progress
    start = monotonic_ns()
    result = send(body, **options)
    record = {
        "step": tag(step_key),
        "first_delta_ms": first_delta,
        "elapsed_ms": (monotonic_ns() - start) // 1_000_000,
        **shape,
    }
    try:
        print(
            MARKER + json.dumps(record, separators=(",", ":")),
            file=sys.stderr,
            flush=True,
        )
    except OSError:
        # A closed diagnostic sink cannot invalidate an answered model request.
        # The journal reader reports this step as missing wire evidence.
        return result
    return result
