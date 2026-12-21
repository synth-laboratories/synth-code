"""Describe native extension read refusals using their durable call bindings."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass

from .limits import LIMITS
from .cells import sanitize_text

_REASONS = {
    "plugin_grant_revoked": "Access was revoked before the read ran",
    "plugin_binding_changed": "The read no longer matched the approved binding",
    "plugin_unavailable": "Extension unavailable",
    "plugin_host_unavailable": "Extension runtime unavailable",
    "plugin_host_timeout": "Extension runtime timed out",
    "plugin_host_failed": "Extension runtime failed",
    "plugin_host_reply_unavailable": "Extension runtime returned no reply",
    "plugin_dispatch_refused": "Extension runtime returned an invalid reply",
    "plugin_approval_invalid": "Approval did not match this read",
    "plugin_arguments_out_of_scope": "Arguments outside the approved scope",
}
_PLUGIN_EFFECT = re.compile(r"plugin-read-[0-9a-f]{32}")
_PACKAGE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_TRACK_LIMIT = LIMITS.plugin_read_tracked_entries

_CallKey = tuple[str, int, str]


@dataclass(frozen=True)
class PluginReadRefusal:
    effect: str
    subject: str
    reason: str
    detail: str
    # The refusal code, for a short row (`access revoked`); it is the first line of DETAIL.
    code: str = ""


def _object(raw: object) -> dict:
    if not isinstance(raw, str) or len(raw) > 16_384:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _context(raw: object) -> tuple[str, ...]:
    request = _object(raw)
    package = request.get("package")
    result = (package,) if isinstance(package, str) and _PACKAGE.fullmatch(package) else ()
    path = request.get("source_path")
    if "source_path" not in request:
        path = _object(request.get("arguments_json")).get("source_path")
    if (
        isinstance(path, str)
        and 0 < len(path) <= LIMITS.plugin_read_source_path_chars_max
        and all(part not in {"", ".", ".."} for part in path.split("/"))
        and all(ch.isprintable() for ch in path)
    ):
        return (*result, path)
    return result


class PluginReadStatus:
    def __init__(self) -> None:
        self._calls: OrderedDict[_CallKey, tuple[str, ...]] = OrderedDict()
        self._effects: OrderedDict[str, tuple[str, ...]] = OrderedDict()

    def observe(self, event: Mapping) -> PluginReadRefusal | None:
        kind, data = event["kind"], event["payload"]
        turn, step = event.get("turn"), data.get("step")
        effect = data.get("effect")
        if kind == "step.answered" and isinstance(turn, str) and type(step) is int:
            for call in data.get("function_calls") or ():
                if isinstance(call, dict) and call.get("name") == "plugin_read":
                    call_id = call.get("call_id")
                    if isinstance(call_id, str):
                        self._calls[turn, step, call_id] = _context(call.get("arguments"))
                        if len(self._calls) > _TRACK_LIMIT:
                            self._calls.popitem(last=False)
        elif kind == "tool.approval_pending" and isinstance(turn, str) and type(step) is int:
            call_id, effect_id = data.get("call_id"), data.get("effect_id")
            if isinstance(call_id, str) and isinstance(effect_id, str):
                context = self._calls.pop((turn, step, call_id), None)
                if context is not None:
                    self._remember(effect_id, context)
        elif kind == "effect.proposed" and data.get("action") == "plugin_read" and isinstance(effect, str):
            self._remember(effect, self._effects.get(effect, ()))
        elif isinstance(effect, str) and (
            kind == "effect.refused" or (kind == "effect.reconciled" and data.get("result") == "refused")
        ):
            return self._refusal(effect, data)
        return None

    def context(self, effect: str) -> tuple[str, ...]:
        """The package and source path of a remembered read, or ()."""
        return self._effects.get(effect, ())

    def _remember(self, effect: str, context: tuple[str, ...]) -> None:
        self._effects[effect] = context
        if len(self._effects) > _TRACK_LIMIT:
            self._effects.popitem(last=False)

    def _refusal(self, effect: str, data: Mapping) -> PluginReadRefusal | None:
        refusal = data.get("refusal")
        refusal = refusal if isinstance(refusal, Mapping) else {}
        typed, detail = refusal.get("code"), data.get("detail")
        code = next((value for value in (typed, detail) if isinstance(value, str) and value in _REASONS), None)
        if code is None:
            return None
        if effect not in self._effects and not _PLUGIN_EFFECT.fullmatch(effect):
            return None
        context = self._effects.get(effect, ())
        fields = [code]
        ids = refusal.get("ids")
        ids = ids if isinstance(ids, Mapping) else {}
        for label, value in (
            ("Fault code", typed),
            ("Stage", refusal.get("stage")),
            ("Failed check", refusal.get("failed_check")),
            ("Cause", refusal.get("cause")),
            ("Detail", data.get("detail")),
            ("Run", ids.get("run")),
            ("Turn", ids.get("turn")),
            ("Effect", effect),
            ("Operation", data.get("op_id")),
            ("Dispatch sequence", data.get("dispatch_seq")),
        ):
            if type(value) is int:
                fields.append(f"{label} · {value}")
            elif isinstance(value, str) and value and value != code:
                fields.append(f"{label} · {sanitize_text(value)}")
        return PluginReadRefusal(effect, " · ".join(context), _REASONS[code], "\n".join(fields), code)
