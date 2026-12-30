"""Try steps at one place of a Lean file, in confinement, and say what each one leaves (0.0.8).

A trial is not a check. It reads no verdict from the kernel, keeps no receipt and writes no file, so
no outcome here gives a claim any standing. Only ``notebook_theory`` with its kernel replay does that.

Actor: a model, which wrote the steps. Operation: Lean elaborates them, which can run code. Resource:
this computer. Authority: the screen refuses text that could act, for the file, for each step alone and
for the step in its place; then Lean runs in the sandbox of ``notebook_lean_worker``.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_check import LeanInputs
from .notebook_lean_edit import find_declaration
from .notebook_lean_lexer import TheoryError, scan
from .notebook_lean_outline import DeclarationKind, Outlined
from .notebook_lean_project import find_module
from .notebook_lean_screen import DialectError, screen
from .notebook_lean_trial_program import PROGRAM, Step, TrialReportError, decode_lines
from .notebook_lean_worker import SANDBOX, LeanExit, LeanStopped, StopReason, run_lean
from .notebook_limited import cut_text
from .notebook_theory_epistemic import STANDARD_AXIOMS
from .notebook_theory_source import check_dialect

__all__ = (
    "CLOSING_STEPS", "LeanTrialRefused", "TrialOutcome", "TrialRefusal", "TrialReport", "TrialRequest", "TriedStep",
    "run_trial",
)

# Cheap ones first: a search ends at the first that leaves no goal. One the file's imports lack is left out.
CLOSING_STEPS = (
    "rfl", "assumption", "trivial", "decide", "omega", "norm_num", "simp", "simp_all", "ring", "positivity",
    "linarith", "field_simp", "grind", "nlinarith", "aesop",
)
_SECONDS = LIMITS.notebook_lean_trial_seconds
_TEXT_CHARS = LIMITS.notebook_lean_trial_text_chars


class TrialRefusal(StrEnum):
    """Why nothing was tried. The screen, the project and the worker have codes of their own."""

    UNAVAILABLE = "lean_trial_unavailable"
    LEAN_UNSUPPORTED = "lean_trial_lean_unsupported"
    DECLARATION = "lean_trial_declaration_unknown"
    HOLE_NOT_NAMED = "lean_trial_hole_not_named"
    HOLE_UNKNOWN = "lean_trial_hole_unknown"
    HOLE_NOT_REACHED = "lean_trial_hole_not_reached"
    IMPORT_FAILED = "lean_trial_import_failed"


class LeanTrialRefused(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = str(code), detail
        super().__init__(f"{code}: {detail}")


class TrialOutcome(StrEnum):
    """What one step left at the place. No word here says that anything is proved."""

    NO_GOAL_LEFT = "no_goal_left_unchecked"
    GOALS_LEFT = "goals_left"
    GOAL_UNCHANGED = "goal_unchanged"
    RESTS_ON_SORRY = "rests_on_sorry"
    ERROR = "lean_error"
    REFUSED = "refused_before_lean"
    TIME_LIMIT = "time_limit"
    NOT_TRIED = "not_tried"


@dataclass(frozen=True, slots=True)
class TrialRequest:
    """``hole`` counts the ``sorry`` of the proof from 1. 0 stands for the whole proof."""

    inputs: LeanInputs
    declaration: str
    hole: int | None
    steps: tuple[str, ...]
    executable: Path
    owner: Path
    stop_at_first: bool = False
    timeout_seconds: int = _SECONDS
    memory_bytes: int = LIMITS.notebook_lean_trial_memory_bytes


@dataclass(frozen=True, slots=True)
class TriedStep:
    step: str
    outcome: TrialOutcome
    goals: tuple[str, ...] = ()
    detail: str = ""
    # Axioms beyond Lean's three standard ones. The ordinary check refuses them.
    axioms: tuple[str, ...] = ()
    # The step uses the theorem it stands in. Lean accepts that only when the recursion ends.
    uses_itself: bool = False


@dataclass(frozen=True, slots=True)
class TrialReport:
    line: int
    goals_before: tuple[str, ...]
    steps: tuple[TriedStep, ...]
    not_in_library: tuple[str, ...]
    # Errors Lean gave above the place. A step can rest on what failed there.
    errors_above: tuple[tuple[int, str], ...]
    seconds: float


@dataclass(frozen=True, slots=True)
class _Hole:
    """The file up to the end of the declaration, with one placeholder at ``start``."""

    text: str
    start: int

    @property
    def end(self) -> int:
        return self.start + len("sorry")

    @property
    def line(self) -> int:
        return self.text.count("\n", 0, self.start) + 1

    @property
    def offset(self) -> int:
        return len(self.text[: self.start].encode())

    def filled(self, step: str) -> str:
        return f"{self.text[: self.start]}(\n{step}\n){self.text[self.end :]}"


def _whole_proof(text: str, item: Outlined) -> _Hole:
    if item.kind not in (DeclarationKind.THEOREM, DeclarationKind.LEMMA):
        raise LeanTrialRefused(TrialRefusal.HOLE_UNKNOWN, f"{item.kind} {item.name} has no sorry")
    head = text[: item.proof_start].rstrip() + " := by\n  "
    return _Hole(head + "sorry\n", len(head))


def _hole(text: str, name: str, hole: int | None) -> _Hole:
    try:
        item = find_declaration(text, name)
    except TheoryError as exc:
        raise LeanTrialRefused(TrialRefusal.DECLARATION, f"{exc}: {name}") from exc
    found = [
        _Hole(text[: item.end] + "\n", token.start)
        for token in scan(text).tokens
        if token.components == ("sorry",) and item.proof_start <= token.start < item.end
    ]
    if hole == 0 or (hole is None and not found):
        return _whole_proof(text, item)
    lines = ", ".join(str(place.line) for place in found)
    if hole is None and len(found) > 1:
        raise LeanTrialRefused(
            TrialRefusal.HOLE_NOT_NAMED, f"the proof has {len(found)} sorry, on lines {lines}; name one by its number"
        )
    number = 1 if hole is None else hole
    if not 1 <= number <= len(found):
        raise LeanTrialRefused(TrialRefusal.HOLE_UNKNOWN, f"the proof has {len(found)} sorry" + (f", on lines {lines}" * bool(lines)))
    return found[number - 1]


def _step_refusal(file: str, hole: _Hole, step: str) -> TriedStep | None:
    """The screen's answer for one step: by itself, and in its place, where the file has its own notation."""
    try:
        if imported := screen("step", step):
            return TriedStep(step, TrialOutcome.REFUSED, detail=f"step imports {imported[0].module}")
        screen(file, hole.filled(step))
    except TheoryError as exc:
        return TriedStep(step, TrialOutcome.REFUSED, detail=str(exc))
    return None


def _tried(text: str, step: Step) -> TriedStep:
    if step.goals is None:
        return TriedStep(text, TrialOutcome.ERROR, detail=step.error or "")
    if step.goals:
        outcome = TrialOutcome.GOAL_UNCHANGED if step.unchanged else TrialOutcome.GOALS_LEFT
        return TriedStep(text, outcome, goals=step.goals)
    outcome = TrialOutcome.RESTS_ON_SORRY if "sorryAx" in step.axioms else TrialOutcome.NO_GOAL_LEFT
    beyond = tuple(name for name in step.axioms if name not in STANDARD_AXIOMS)
    return TriedStep(text, outcome, axioms=beyond, uses_itself=step.recursive)


class _Staged:
    """The copy that Lean works in. Every run draws on the same time limit."""

    def __init__(self, request: TrialRequest, folder: Path) -> None:
        self.request, self.folder = request, folder
        self.module_folder = folder / request.inputs.module_root
        self.deadline = time.monotonic() + request.timeout_seconds
        for file, content in request.inputs.files.items():
            self.write(file, content)

    def write(self, file: str, content: bytes) -> None:
        place = self.folder / file
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes(content)

    def lean(self, *arguments: str) -> LeanExit | LeanStopped:
        return run_lean(
            self.request.executable, self.folder, ("-t", "0", "-j", "1", *arguments),
            max(0, int(self.deadline - time.monotonic())),
            module_folder=self.module_folder, compiled_roots=self.request.inputs.compiled_roots,
            memory_bytes=self.request.memory_bytes,
        )

    def compile_imports(self) -> None:
        for file in self.request.inputs.order[:-1]:
            result = self.lean(f"--root={self.module_folder}", "-o", file.removesuffix(".lean") + ".olean", file)
            if isinstance(result, LeanStopped):
                raise LeanTrialRefused(result.reason, result.detail)
            if result.code != 0:
                raise LeanTrialRefused(TrialRefusal.IMPORT_FAILED, self.scrubbed(result.output))

    def scrubbed(self, said: str) -> str:
        """Lean names the folders it searched. They say where the owner keeps things."""
        for place in (self.folder, *self.request.inputs.compiled_roots):
            said = said.replace(f"{place}/", "").replace(str(place), "")
        return said


def _screen_file(inputs: LeanInputs, text: str) -> None:
    file = inputs.order[-1]
    modules = {name: (path, inputs.files[path]) for name, path in inputs.modules().items()}
    modules = {name: (path, text.encode() if path == file else data) for name, (path, data) in modules.items()}
    try:
        check_dialect(modules, compiled=lambda module: find_module(inputs.compiled_roots, module) is not None)
    except DialectError as exc:
        raise LeanTrialRefused(exc.code, str(exc)) from exc


def _run(staged: _Staged, hole: _Hole, steps: Sequence[str]) -> tuple[LeanExit | LeanStopped, str]:
    """Lean's ending and the lines it wrote before it. The program and its files are ours, in a folder of their own."""
    ours = Path(tempfile.mkdtemp(prefix="trial-", dir=staged.folder))
    files: Mapping[str, str] = {"Main.lean": PROGRAM, "Source.lean": hole.text, "steps.json": json.dumps(steps)}
    for name, text in files.items():
        (ours / name).write_text(text, encoding="utf-8")
    here = ours.relative_to(staged.folder)
    result = staged.lean(
        "--run", *(str(here / name) for name in ("Main.lean", "Source.lean")), str(hole.offset),
        str(here / "steps.json"), str(here / "lines.jsonl"), "first" if staged.request.stop_at_first else "all",
        ",".join(staged.request.inputs.modules()),
    )
    lines = ours / "lines.jsonl"
    return result, lines.read_text(encoding="utf-8", errors="replace") if lines.is_file() else ""


def _unanswered(result: LeanExit | LeanStopped, said: str) -> LeanTrialRefused:
    """Why the program wrote no line about the place."""
    if isinstance(result, LeanStopped):
        return LeanTrialRefused(result.reason, result.detail)
    return LeanTrialRefused(TrialRefusal.LEAN_UNSUPPORTED, f"this Lean release cannot run a trial: {said}")


def _after(result: LeanExit | LeanStopped, *, stopped_early: bool) -> tuple[TrialOutcome, str]:
    """What to say of the first step without a line."""
    if stopped_early:
        return TrialOutcome.NOT_TRIED, ""
    if isinstance(result, LeanStopped) and result.reason is not StopReason.TIME_LIMIT:
        return TrialOutcome.ERROR, f"{result.reason}: {result.detail}"
    return (TrialOutcome.TIME_LIMIT, "") if isinstance(result, LeanStopped) else (TrialOutcome.NOT_TRIED, "")


def run_trial(request: TrialRequest) -> TrialReport:
    """Raise ``LeanTrialRefused`` when nothing was tried. Nothing remains on disk."""
    started = time.monotonic()
    if sys.platform != "darwin" or not SANDBOX.is_file():
        raise LeanTrialRefused(TrialRefusal.UNAVAILABLE, "Lean runs confined on macOS only")
    file = request.inputs.order[-1]
    text = request.inputs.files[file].decode("utf-8").replace("\r\n", "\n")
    hole = _hole(text, request.declaration, request.hole)
    _screen_file(request.inputs, hole.text)
    refused = {i: found for i, step in enumerate(request.steps) if (found := _step_refusal(file, hole, step))}
    sent = [i for i in range(len(request.steps)) if i not in refused]
    if not sent:
        return TrialReport(hole.line, (), tuple(refused.values()), (), (), round(time.monotonic() - started, 2))
    with tempfile.TemporaryDirectory(prefix="lean-trial-", dir=request.owner) as folder:
        staged = _Staged(request, Path(folder))
        staged.compile_imports()
        result, lines = _run(staged, hole, [request.steps[i] for i in sent])
        said = staged.scrubbed(result.output if isinstance(result, LeanExit) else "")
        try:
            place, ended = decode_lines(staged.scrubbed(lines))
        except TrialReportError as exc:
            raise _unanswered(result, said or str(exc)) from exc
    if not place.goals:
        shown = "; ".join(f"line {line}: {error}" for line, error in place.errors)
        raise LeanTrialRefused(TrialRefusal.HOLE_NOT_REACHED, shown or "Lean met no goal there")
    tried = {**refused, **{sent[step.number]: _tried(request.steps[sent[step.number]], step) for step in ended}}
    closed = any(item.outcome is TrialOutcome.NO_GOAL_LEFT for item in tried.values())
    outcome, detail = _after(result, stopped_early=request.stop_at_first and closed)
    for i in sent:
        if i not in tried:
            tried[i] = TriedStep(request.steps[i], outcome, detail=detail)
            outcome, detail = TrialOutcome.NOT_TRIED, ""
    absent = {sent[step.number] for step in ended if not step.parsed} if request.stop_at_first else set()
    return TrialReport(
        line=hole.line, goals_before=place.goals,
        steps=tuple(replace(tried[i], detail=cut_text(tried[i].detail, _TEXT_CHARS)) for i in sorted(tried) if i not in absent),
        not_in_library=tuple(request.steps[i] for i in sorted(absent)),
        errors_above=place.errors, seconds=round(time.monotonic() - started, 2),
    )
