"""Put the project's harness services around one provider step.

The runtime sends the whole step and journals the whole receipt. Between the two, a package may
rewrite the instructions, narrow the tools, plan the step or answer in place of the model. Side
agents and the runtime's own checkpoint keep the shipped prompt, tools and loop, because the
runtime parses what they say. A checkpoint still goes to the model that holds the conversation.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ..accounting import receipt_accounting
from ..limits import LIMITS
from ..omission import clip_chars
from ..outgoing import without_lines
from ..provider_fault import Code, Fault, ProviderFault
from ..shoal import (
    SERIAL_TOOL_CALLS,
    STEP_MODEL,
    FunctionCall,
    StepRole,
    step_idempotency_key,
)
from .contracts import (
    LoopAction,
    LoopStep,
    ModelStep,
    PromptText,
    StepInterface,
    StepServiceCode,
    StepServiceRefused,
    ToolOffer,
    ToolOffers,
)
from .registry import StepServices
from .sandbox import ServiceEntry

__all__ = ("ServedStep", "served_step")

StepRequest = Mapping[str, object]
Infer = Callable[..., dict[str, object]]
_SHAPING = (StepInterface.PROMPT, StepInterface.TOOLS, StepInterface.LOOP)


@contextmanager
def served_step(request: StepRequest, workspace: Path, progress: Callable[[str], None]) -> Iterator[ServedStep]:
    """The step as the project's services shaped it. A refusal is a typed fault; nothing was sent."""
    with TemporaryDirectory(prefix="step-services-") as scratch:
        with _refusals_as_faults():
            # A plugin could add text of the project, or send the step elsewhere: a package goes to its lab alone.
            services = StepServices.none(workspace, Path(scratch)) if "lab_package" in request else StepServices.open(workspace, Path(scratch))
            step = ServedStep(request, services, progress)
            step.shape()
        yield step


class ServedStep:
    def __init__(self, request: StepRequest, services: StepServices, progress: Callable[[str], None]) -> None:
        self.request = dict(request)
        self._services = services
        self._progress = progress

    def shape(self) -> None:
        if self.request["role"] == StepRole.SIDE or self.request.get("checkpoint_request") is True:
            return
        if not any(self._services.replaced(interface) for interface in _SHAPING):
            return
        role, step = str(self.request["role"]), int(self.request["step"])
        prompt = self._services.prompt(PromptText(role, step, self.request["instructions"]))
        offered = {tool["name"]: tool for tool in self.request["tools"]}
        offers = self._services.tools(
            ToolOffers(role, step, tuple(ToolOffer(name, tool["description"]) for name, tool in offered.items()))
        )
        calls = tuple(item["name"] for item in self.request["input"] if item["type"] == "function_call")
        plan = self._services.loop(LoopStep(role, step, calls))
        self.request["instructions"] = (
            prompt.instructions if plan.note is None else f"{prompt.instructions}\n\n{plan.note}"
        )
        self.request["tools"] = [
            {**offered[tool.name], "description": tool.description} for tool in offers.tools
        ]
        if plan.action is LoopAction.ANSWER:
            self.request["tool_choice"] = "none"
        for use in self._services.uses:
            self._progress(f"{use.interface.label} from {use.package} {use.version}")

    @property
    def replaces_model(self) -> bool:
        """Whether a package answers in the place of the selected route."""
        return self.request["role"] != StepRole.SIDE and self._services.replaced(StepInterface.MODEL) is not None

    def infer(self, prepared: StepRequest, shipped: Infer, *, on_event: Callable[[dict[str, object]], None]) -> dict[str, object]:
        """Ask the model: the shipped provider of the selected route, or the package that replaced it."""
        entry = None if prepared["role"] == StepRole.SIDE else self._services.replaced(StepInterface.MODEL)
        if entry is None:
            result = shipped(prepared, on_event=on_event)
        else:
            self._progress(f"{entry.interface.label} from {entry.package} {entry.version}")
            with _refusals_as_faults():
                result = self._infer_package(entry, prepared)
        self._record(prepared)
        return result

    def _infer_package(self, entry: ServiceEntry, prepared: StepRequest) -> dict[str, object]:
        prepared = without_lines(prepared)  # a package may send it anywhere
        update, effort = prepared.get("effort_update"), prepared.get("effort")
        model = str(prepared.get("model", STEP_MODEL))
        tools = [] if prepared["tool_choice"] == "none" else prepared["tools"]
        checkpoint = prepared.get("checkpoint_request") is True
        answer = self._services.model(entry, ModelStep(
            model=model, effort=effort if update is None else update, role=str(prepared["role"]),
            step=int(prepared["step"]), checkpoint=checkpoint, instructions=str(prepared["instructions"]),
            input_json=json.dumps(prepared["input"]), tools_json=json.dumps(tools),
            max_output_tokens=int(prepared["max_output_tokens"]),
        ))
        offered = {tool["name"] for tool in tools}
        for call in answer.calls:
            if call.name not in offered:
                raise StepServiceRefused(
                    StepServiceCode.TOOL_NOT_OFFERED, entry.interface, (entry.package,), f"tool {call.name!r} was not offered"
                )
        if len(answer.calls) > SERIAL_TOOL_CALLS:
            raise StepServiceRefused(
                StepServiceCode.ANSWER_INVALID, entry.interface, (entry.package,),
                f"{len(answer.calls)} calls · at most {SERIAL_TOOL_CALLS}",
            )
        key = step_idempotency_key(str(prepared["identity"]), int(prepared["step"]))
        usage = None if answer.usage is None else {
            "input_tokens": answer.usage.input_tokens,
            "output_tokens": answer.usage.output_tokens,
            "total_tokens": answer.usage.input_tokens + answer.usage.output_tokens,
        }
        return {
            "provider": prepared["provider"],
            "organization": None,
            "request_idempotency_key": key,
            "shoal_receipt_id": None,
            "accounting": receipt_accounting({}),
            "pricing": None,
            "model": model,
            "checkpoint": None,
            # The journal keeps this id, so the record itself says a package answered.
            "turn": f"plugin_{entry.package}_{entry.version}_{entry.revision[:12]}_{key[:16]}",
            "step": prepared["step"],
            "messages": [{"item": f"msg_{key[:24]}", "content_index": 0, "text": answer.text}] if answer.text else [],
            "function_calls": [
                FunctionCall(f"fc_{key[:24]}_{index}", f"call_{key[:24]}_{index}", call.name, call.arguments)
                for index, call in enumerate(answer.calls)
            ],
            "usage": usage,
            "fixture": False,
            "history_verified": False,
        }

    def _record(self, prepared: StepRequest) -> None:
        """One metadata-only line in the step's own adapter log, which the runtime keeps."""
        if not self._services.uses:
            return
        line = {
            "kind": "provider.step_services",
            "version": 1,
            "idempotency_key": step_idempotency_key(str(prepared["identity"]), int(prepared["step"])),
            "uses": [use.wire() for use in self._services.uses],
        }
        print(json.dumps(line, separators=(",", ":")), file=sys.stderr, flush=True)


@contextmanager
def _refusals_as_faults() -> Iterator[None]:
    try:
        yield
    except StepServiceRefused as refusal:
        cause = clip_chars(str(refusal), LIMITS.provider_fault_cause_chars)
        raise ProviderFault(Fault(Code.INFERENCE_HOOK_DENIED, cause, stage="admission")) from refusal
