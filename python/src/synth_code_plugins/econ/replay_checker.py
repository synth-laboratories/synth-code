"""The Lean checker that this build ships, or its absence by name."""

from __future__ import annotations

from pathlib import Path

from synth_code.edition import Feature, feature_available

from .backend.synth_econ_replay import LeanChecker, LeanCode, LeanFinding, LeanSources

__all__ = ["NoLeanChecker", "replay_checker"]


class NoLeanChecker:
    """Stands for a build without the notebook, the part that runs Lean."""

    def check(self, sources: LeanSources, staging: Path) -> LeanFinding:
        return LeanFinding(
            LeanCode.CHECKER_NOT_SHIPPED, "this build has no notebook, which runs Lean"
        )


def replay_checker(lean: Path | None = None, project: Path | None = None) -> LeanChecker:
    """``None`` takes the choice in Notebook settings."""
    if not feature_available(Feature.NOTEBOOK):
        return NoLeanChecker()
    # A release without the notebook does not ship this module.
    from .lean_checker import LeanSelection, NotebookLean

    return NotebookLean(LeanSelection(lean, project))
