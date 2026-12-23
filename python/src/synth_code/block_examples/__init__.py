"""Panel scripts that ship with Synth Code. `synth-code blocks examples NAME` prints one to copy and change."""
from __future__ import annotations

from enum import StrEnum
from importlib.resources import files

__all__ = ["Example", "source"]


class Example(StrEnum):
    EXPERIMENT = "experiment"
    PROOF = "proof"
    TRIAGE = "triage"


def source(example: Example) -> str:
    return files(__name__).joinpath(f"{example.value}.lua").read_text(encoding="utf-8")
