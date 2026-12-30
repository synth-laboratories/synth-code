"""The two trial tools a connected coding run is offered: try steps in Lean, and search for a closing one (0.0.8).

Lean runs, so the owner's approval of the call comes first: ``mcp_host/catalog/synth-notebook.toml`` does not
list these tools as reads, and Core asks on a card. An agent that has no card, such as a side agent, is not
offered them, so they are absent from ``notebook_mcp.TOOL_SOURCES``.

Authority: the owner's read grant for the file and for every project file it imports, and the Lean and Lean
project the owner selected. Compiled modules of that project's own folder stay closed, because a goal or an
error can quote them and the owner shared only files. Nothing is written, and nothing is a check.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from . import notebook_access as access
from . import notebook_theory as theory
from .limits import LIMITS
from .notebook_grant_binding import NotebookGrantBinding, require_text
from .notebook_lean_check import LeanInputs
from .notebook_lean_project import LeanProjectError, find_module, visible_roots
from .notebook_lean_toolchain import LeanToolchainError, library_build, read_build
from .notebook_lean_trial import (
    CLOSING_STEPS,
    LeanTrialRefused,
    TrialReport,
    TrialRequest,
    TriedStep,
    run_trial,
)
from .notebook_limited import cut_text
from .notebook_policy import PolicyError
from .notebook_project import NotebookProject
from .notebook_runtime import RuntimeConfigError
from .notebook_theory_source import (
    TheoryError,
    imported_modules,
    local_modules,
    module_name,
    read_sources,
)
from .notebook_workspace import CodeFolder

__all__ = ("LEAN_TRIAL_TOOLS", "LeanTrialTool", "LeanTrialToolName", "lean_trial")

_STEPS_MAX = LIMITS.notebook_lean_trial_steps_max
_STEP_CHARS_MAX = LIMITS.notebook_lean_trial_step_chars_max
_GOALS_SHOWN = LIMITS.notebook_lean_trial_goals_shown
_GOAL_CHARS = LIMITS.notebook_lean_trial_text_chars
_STANDING = "none: a trial is not a check, and it proves nothing"


class LeanTrialToolName(StrEnum):
    TRY = "notebook_lean_try"
    CLOSE = "notebook_lean_close"


class LeanTrialToolRefusal(StrEnum):
    NOT_LEAN = "lean_trial_file_not_lean"
    STEPS_INVALID = "lean_trial_steps_invalid"
    IMPORT_NOT_SHARED = "lean_trial_import_not_shared"
    LEAN_MISSING = "lean_trial_lean_not_selected"
    TOOLCHAIN = "lean_toolchain_mismatch"
    SOURCE = "lean_trial_source_unreadable"


@dataclass(frozen=True, slots=True)
class LeanTrialTool:
    name: LeanTrialToolName
    description: str
    input_schema: Mapping[str, object]


def _schema(required: tuple[str, ...], **properties: object) -> dict[str, object]:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_PLACE = {
    "target": {"type": "string", "maxLength": 1024, "description": "Path of a shared .lean file."},
    "declaration": {"type": "string", "maxLength": 256, "description": "Full name of the theorem."},
    "hole": {
        "type": "integer", "minimum": 0,
        "description": "Which sorry of the proof, from 1; 0 replaces the whole proof. Not needed with one sorry or none.",
    },
}
_NOT_A_CHECK = "This is a trial and not a check: no outcome means proved. Nothing is written."
LEAN_TRIAL_TOOLS: tuple[LeanTrialTool, ...] = (
    LeanTrialTool(
        LeanTrialToolName.TRY,
        f"Try up to {_STEPS_MAX} different steps at one sorry of a shared Lean file in one call, each from the same goal. "
        "A step is a tactic block or a proof term. For each: no goal left, the goals it leaves, or Lean's error; and the "
        f"goal before. Send several at once. {_NOT_A_CHECK}",
        _schema(
            ("target", "declaration", "steps"), **_PLACE,
            steps={
                "type": "array", "minItems": 1, "maxItems": _STEPS_MAX,
                "items": {"type": "string", "minLength": 1, "maxLength": _STEP_CHARS_MAX},
            },
        ),
    ),
    LeanTrialTool(
        LeanTrialToolName.CLOSE,
        "Try the usual closing tactics (simp, omega, linarith, aesop and others the file's imports have) at one sorry of a "
        f"shared Lean file, and stop at the first that leaves no goal. {_NOT_A_CHECK}",
        _schema(("target", "declaration"), **_PLACE),
    ),
)


def _steps(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= _STEPS_MAX:
        raise LeanTrialRefused(LeanTrialToolRefusal.STEPS_INVALID, f"steps must be a list of 1 to {_STEPS_MAX}")
    if not all(isinstance(step, str) and step.strip() and len(step) <= _STEP_CHARS_MAX and "\x00" not in step for step in value):
        raise LeanTrialRefused(LeanTrialToolRefusal.STEPS_INVALID, f"a step is 1 to {_STEP_CHARS_MAX} characters of text")
    return tuple(value)


def _inputs(project: NotebookProject | CodeFolder, binding: NotebookGrantBinding, file: str) -> LeanInputs:
    """The file and what it imports from the project, each under the grant, and the libraries the owner selected."""
    owner = binding.owner
    access.check_grant(project, owner, binding.agent_id, binding.grant_id, "read", file)
    if not file.endswith(".lean"):
        raise LeanTrialRefused(LeanTrialToolRefusal.NOT_LEAN, "target must be a .lean file")
    found = local_modules(project.root, file)
    for path in found.dependencies:
        try:
            access.check_grant(project, owner, binding.agent_id, binding.grant_id, "read", path)
        except access.AccessError as exc:
            # Its name can come from a file that is not shared either.
            raise LeanTrialRefused(
                LeanTrialToolRefusal.IMPORT_NOT_SHARED, "a project file that this one imports is not shared"
            ) from exc
    files = read_sources(project.root, file, found.dependencies)
    selected = theory.selected_lean_project(project, owner)
    names = [module_name(found.module_root, path) for path in files]
    roots = visible_roots(selected, names) if selected else ()
    packages = tuple(root for root in roots if selected is not None and root != selected.own_root)
    return LeanInputs(files, (*found.dependencies, file), found.module_root, packages)


def _require_same_build(executable: Path, inputs: LeanInputs) -> None:
    """Compiled modules load only in the exact Lean that wrote them."""
    for data in inputs.files.values():
        for module in imported_modules(data):
            compiled = find_module(inputs.compiled_roots, module)
            if compiled is None:
                continue
            ours, theirs = library_build(executable), read_build(compiled)
            if ours != theirs:
                raise LeanTrialRefused(
                    LeanTrialToolRefusal.TOOLCHAIN,
                    f"the Lean project was compiled with {theirs.version}; the selected Lean is {ours.version}",
                )
            return


def _step_wire(step: TriedStep) -> dict[str, object]:
    row: dict[str, object] = {"step": step.step, "outcome": str(step.outcome)}
    if step.goals:
        row["goals_after"] = [cut_text(goal, _GOAL_CHARS) for goal in step.goals[:_GOALS_SHOWN]]
        row["goals_after_count"] = len(step.goals)
    if step.detail:
        row["lean_said"] = step.detail
    if step.axioms:
        row["axioms"] = list(step.axioms)
    if step.uses_itself:
        row["uses_itself"] = True
    return row


def _wire(file: str, declaration: str, report: TrialReport, *, closing: bool) -> dict[str, object]:
    return {
        "domain": "theory", "mode": "trial", "standing": _STANDING, "target": file, "declaration": declaration,
        "line": report.line, "goals_before": [cut_text(goal, _GOAL_CHARS) for goal in report.goals_before],
        "steps": [_step_wire(step) for step in report.steps], "seconds": report.seconds,
        "errors_above": [
            {"line": line, "lean_said": cut_text(text, _GOAL_CHARS)} for line, text in report.errors_above[:_GOALS_SHOWN]
        ],
        "errors_above_count": len(report.errors_above),
        **({"not_in_library": list(report.not_in_library)} if closing else {}),
    }


def lean_trial(
    project: NotebookProject | CodeFolder, binding: NotebookGrantBinding, tool: LeanTrialToolName, *,
    target: str, declaration: str, steps: Sequence[str] | None = None, hole: int | None = None,
) -> dict[str, object]:
    file = require_text(target, "target", maximum=1024)
    name = require_text(declaration, "declaration", maximum=256)
    if hole is not None and (type(hole) is not int or hole < 0):
        raise LeanTrialRefused(LeanTrialToolRefusal.STEPS_INVALID, "hole must be a whole number from 0")
    closing = tool is LeanTrialToolName.CLOSE
    chosen = CLOSING_STEPS if closing else _steps(steps)
    try:
        inputs = _inputs(project, binding, file)
        executable = theory.lean_executable(project, binding.owner)
        if executable is None:
            raise LeanTrialRefused(LeanTrialToolRefusal.LEAN_MISSING, "the owner has selected no Lean")
        _require_same_build(executable, inputs)
        report = run_trial(TrialRequest(inputs, name, hole, chosen, executable, binding.owner, stop_at_first=closing))
    except (LeanProjectError, LeanToolchainError, RuntimeConfigError) as exc:
        raise LeanTrialRefused(exc.code, "the Lean the owner selected cannot be used") from exc
    except (TheoryError, PolicyError) as exc:
        raise LeanTrialRefused(LeanTrialToolRefusal.SOURCE, str(exc)) from exc
    return _wire(file, name, report, closing=closing)
