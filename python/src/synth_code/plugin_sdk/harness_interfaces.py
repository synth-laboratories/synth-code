"""The harness services a package may replace, by the names a manifest uses for them."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

__all__ = ("HARNESS_PREFIX", "StepInterface", "step_interface")

HARNESS_PREFIX = "harness."


class StepInterface(StrEnum):
    """The ``interface`` of a ``[[services]]`` entry. Each has one method and one version line."""

    PROMPT = "harness.prompt"
    TOOLS = "harness.tools"
    LOOP = "harness.loop"
    MODEL = "harness.model"

    @property
    def method(self) -> str:
        return _METHODS[self]

    @property
    def label(self) -> str:
        return _LABELS[self]


_METHODS: Mapping[StepInterface, str] = {
    StepInterface.PROMPT: "build",
    StepInterface.TOOLS: "offer",
    StepInterface.LOOP: "plan",
    StepInterface.MODEL: "answer",
}
_LABELS: Mapping[StepInterface, str] = {
    StepInterface.PROMPT: "Prompt",
    StepInterface.TOOLS: "Tools",
    StepInterface.LOOP: "Loop",
    StepInterface.MODEL: "Model",
}
_BY_NAME: Mapping[str, StepInterface] = {interface.value: interface for interface in StepInterface}


def step_interface(name: str) -> StepInterface | None:
    """The harness service a manifest names, or None for a package's own interface."""
    return _BY_NAME.get(name)
