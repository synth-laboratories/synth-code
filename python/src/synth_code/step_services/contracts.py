"""What each replaceable harness service is asked and may answer.

The runtime owns the turn: it journals every step, admits every tool call, asks for approval and
counts the spend. A service answers one bounded question about one step. An answer can narrow what
the runtime offered and never widen it, and everything a package returns is decoded here once.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from ..plugin_sdk.contracts import JsonObject, JsonValue
from ..plugin_sdk.harness_interfaces import StepInterface

__all__ = (
    "ANSWER_BYTES_MAX",
    "INTERFACE_VERSION",
    "LoopAction",
    "LoopPlan",
    "LoopStep",
    "ModelAnswer",
    "ModelCall",
    "ModelRefusal",
    "ModelStep",
    "PromptText",
    "ServiceUse",
    "StepInterface",
    "StepServiceCode",
    "StepServiceRefused",
    "ToolOffer",
    "ToolOffers",
)

INTERFACE_VERSION = 1
ANSWER_BYTES_MAX = 192 * 1024
_PROMPT_CHARS_MAX = 64 * 1024
_NOTE_CHARS_MAX = 4 * 1024
_DESCRIPTION_CHARS_MAX = 4 * 1024
_DETAIL_CHARS_MAX = 240
_TOKENS_MAX = 2**53


class StepServiceCode(StrEnum):
    """Why a step with a replaced service was not sent. Each cause has its own code."""

    STORE_UNREADABLE = "step_service_store_unreadable"
    PACKAGE_UNREADABLE = "step_service_package_unreadable"
    PACKAGE_BLOCKED = "step_service_package_blocked"
    PACKAGE_CHANGED = "step_service_package_changed"
    AMBIGUOUS = "step_service_ambiguous"
    VERSION_UNSUPPORTED = "step_service_version_unsupported"
    REVOKED = "step_service_revoked"
    SANDBOX_REFUSED = "step_service_sandbox_refused"
    TIMED_OUT = "step_service_timed_out"
    FAILED = "step_service_failed"
    REQUEST_TOO_LARGE = "step_service_request_too_large"
    ANSWER_INVALID = "step_service_answer_invalid"
    TOOL_NOT_OFFERED = "step_service_tool_not_offered"
    MODEL_REFUSED = "step_service_model_refused"


class StepServiceRefused(RuntimeError):
    """A replaced service could not serve this step. The shipped one is never used in its place."""

    def __init__(
        self, code: StepServiceCode, interface: StepInterface | None, packages: Sequence[str], detail: str
    ) -> None:
        self.code = code
        self.interface = interface
        self.packages = tuple(packages)
        self.detail = detail
        subject = " · ".join(part for part in (interface, ", ".join(self.packages)) if part)
        super().__init__(f"{code.value}: {subject}: {detail}")


class ModelRefusal(StrEnum):
    """What a model package says when it cannot serve the step as asked, before it sends anything."""

    MODEL_UNSUPPORTED = "model_unsupported"
    EFFORT_UNSUPPORTED = "effort_unsupported"
    TOOLS_UNSUPPORTED = "tools_unsupported"
    INPUT_UNSUPPORTED = "input_unsupported"
    CREDENTIALS_MISSING = "credentials_missing"
    UPSTREAM_REFUSED = "upstream_refused"
    UPSTREAM_UNREACHABLE = "upstream_unreachable"


@dataclass(frozen=True, slots=True)
class ServiceUse:
    """Which package served one interface on one step."""

    interface: StepInterface
    package: str
    version: str
    revision: str

    def wire(self) -> dict[str, str]:
        return {
            "interface": self.interface.value,
            "package": self.package,
            "version": self.version,
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class PromptText:
    """The instructions of one step, before the project context is added to them."""

    role: str
    step: int
    instructions: str

    def wire(self) -> JsonObject:
        return {"role": self.role, "step": self.step, "instructions": self.instructions}

    def answered(self, answer: JsonObject) -> PromptText:
        fields = _fields(answer, {"instructions"})
        text = _text(fields, "instructions", _PROMPT_CHARS_MAX)
        if not text.strip():
            raise ValueError("instructions are empty")
        return PromptText(self.role, self.step, text)


@dataclass(frozen=True, slots=True)
class ToolOffer:
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class ToolOffers:
    """The tools the model may ask for. The runtime keeps their parameters and runs them."""

    role: str
    step: int
    tools: tuple[ToolOffer, ...]

    def wire(self) -> JsonObject:
        tools: list[JsonValue] = [{"name": tool.name, "description": tool.description} for tool in self.tools]
        return {"role": self.role, "step": self.step, "tools": tools}

    def answered(self, answer: JsonObject) -> ToolOffers:
        offered = {tool.name for tool in self.tools}
        chosen: list[ToolOffer] = []
        for item in _list(_fields(answer, {"tools"}), "tools"):
            fields = _fields(item, {"name", "description"})
            name = _text(fields, "name", _DETAIL_CHARS_MAX)
            if name not in offered:
                raise UnofferedTool(name)
            if any(tool.name == name for tool in chosen):
                raise ValueError(f"tool {name} is named twice")
            chosen.append(ToolOffer(name, _text(fields, "description", _DESCRIPTION_CHARS_MAX)))
        return ToolOffers(self.role, self.step, tuple(chosen))


class UnofferedTool(ValueError):
    """A package named a tool the runtime did not offer on this step."""

    def __init__(self, name: str) -> None:
        super().__init__(f"tool {name!r} was not offered")


class LoopAction(StrEnum):
    CONTINUE = "continue"
    ANSWER = "answer"


@dataclass(frozen=True, slots=True)
class LoopStep:
    """Where the turn stands: its step number and the calls already answered in it."""

    role: str
    step: int
    calls: tuple[str, ...]

    def wire(self) -> JsonObject:
        calls: list[JsonValue] = list(self.calls)
        return {"role": self.role, "step": self.step, "calls": calls}


@dataclass(frozen=True, slots=True)
class LoopPlan:
    """How this step runs. ``ANSWER`` offers no tools, so the step ends the turn."""

    action: LoopAction = LoopAction.CONTINUE
    note: str | None = None

    @classmethod
    def decode(cls, answer: JsonObject) -> LoopPlan:
        fields = _fields(answer, {"action", "note"})
        note = None if fields["note"] is None else _text(fields, "note", _NOTE_CHARS_MAX)
        return cls(LoopAction(_text(fields, "action", _DETAIL_CHARS_MAX)), note)


@dataclass(frozen=True, slots=True)
class ModelStep:
    """The whole request of one step, as the runtime and the other services left it.

    ``input_json`` and ``tools_json`` are the Responses items and function tools as JSON text: a long
    conversation is one bounded string here, not thousands of values to check.
    """

    model: str
    effort: str | None
    role: str
    step: int
    checkpoint: bool
    instructions: str
    input_json: str
    tools_json: str
    max_output_tokens: int

    def wire(self) -> JsonObject:
        return {
            "model": self.model, "effort": self.effort, "role": self.role, "step": self.step,
            "checkpoint": self.checkpoint, "instructions": self.instructions,
            "input_json": self.input_json, "tools_json": self.tools_json, "max_output_tokens": self.max_output_tokens,
        }


@dataclass(frozen=True, slots=True)
class ModelCall:
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class ModelAnswer:
    """What the model said. ``usage`` is ``None`` when the package did not measure it."""

    text: str
    calls: tuple[ModelCall, ...]
    usage: ModelUsage | None

    @classmethod
    def decode(cls, answer: JsonObject) -> ModelAnswer | tuple[ModelRefusal, str]:
        if set(answer) == {"refusal", "detail"}:
            return (
                ModelRefusal(_text(answer, "refusal", _DETAIL_CHARS_MAX)),
                _text(answer, "detail", _DETAIL_CHARS_MAX),
            )
        fields = _fields(answer, {"text", "calls", "usage"})
        text = _text(fields, "text", ANSWER_BYTES_MAX)
        calls = tuple(_call(item) for item in _list(fields, "calls"))
        if not text and not calls:
            raise ValueError("the answer has no text and no call")
        return cls(text, calls, _usage(fields["usage"]))


def _call(item: JsonValue) -> ModelCall:
    fields = _fields(item, {"name", "arguments"})
    arguments = _text(fields, "arguments", ANSWER_BYTES_MAX)
    if not isinstance(json.loads(arguments), dict):
        raise ValueError("call arguments are not a JSON object")  # noqa: TRY004 - a malformed reply is a ValueError, as in the other fields
    return ModelCall(_text(fields, "name", _DETAIL_CHARS_MAX), arguments)


def _usage(value: JsonValue) -> ModelUsage | None:
    if value is None:
        return None
    fields = _fields(value, {"input_tokens", "output_tokens"})
    return ModelUsage(_count(fields, "input_tokens"), _count(fields, "output_tokens"))


def _fields(value: JsonValue, names: set[str]) -> JsonObject:
    if not isinstance(value, dict) or set(value) != names:
        raise ValueError(f"expected an object with {', '.join(sorted(names))}")
    return value


def _text(fields: Mapping[str, JsonValue], name: str, limit: int) -> str:
    value = fields[name]
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{name} is not text of at most {limit} characters")
    return value


def _list(fields: Mapping[str, JsonValue], name: str) -> list[JsonValue]:
    value = fields[name]
    if not isinstance(value, list):
        raise ValueError(f"{name} is not a list")  # noqa: TRY004 - a malformed reply is a ValueError, as in the other fields
    return value


def _count(fields: Mapping[str, JsonValue], name: str) -> int:
    value = fields[name]
    if type(value) is not int or not 0 <= value <= _TOKENS_MAX:
        raise ValueError(f"{name} is not a token count")
    return value
