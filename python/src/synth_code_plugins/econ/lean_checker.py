"""Judges econ proofs with the Lean and Lean project selected in Notebook settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from synth_code import notebook_runtime
from synth_code.notebook_lean_check import (
    CheckOutcome,
    CheckRefusal,
    CheckRequest,
    CheckStatus,
    LeanInputs,
    run_check,
)
from synth_code.notebook_lean_lexer import TheoryError
from synth_code.notebook_lean_project import (
    LeanProject,
    LeanProjectError,
    find_module,
    open_project,
    visible_roots,
)
from synth_code.notebook_lean_screen import DialectRefusal
from synth_code.notebook_lean_setting import validate_lean_project
from synth_code.notebook_lean_toolchain import (
    LeanBuild,
    LeanToolchainError,
    installed_lean,
    library_build,
    read_build,
    release_of,
)
from synth_code.notebook_lean_worker import StopReason
from synth_code.notebook_theory_source import import_order, imported_modules, module_name

from .backend.synth_econ_replay import (
    SOLUTION,
    TARGET,
    LeanCode,
    LeanFinding,
    LeanIdentity,
    LeanPin,
    LeanSources,
)

__all__ = ["LeanSelection", "NotebookLean", "lean_code"]

_CHECK_SECONDS = 1800
_DETAIL_CHARACTERS = 4000
_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
_CODES: Mapping[CheckStatus, LeanCode] = {
    CheckStatus.CHECKED: LeanCode.CHECKED,
    CheckStatus.FAILED: LeanCode.COMPILE_FAILED,
    CheckStatus.UNCONFIRMED: LeanCode.UNCONFIRMED,
    CheckStatus.UNAPPROVED_AXIOMS: LeanCode.UNAPPROVED_AXIOMS,
    CheckStatus.STATEMENT_DIFFERS: LeanCode.STATEMENT_DIFFERS,
    CheckStatus.REFERENCE_FAILED: LeanCode.TARGET_UNREADABLE,
    CheckStatus.REFUSED: LeanCode.SOURCE_REFUSED,
    CheckStatus.LIMITED: LeanCode.LIMIT_REACHED,
    CheckStatus.UNAVAILABLE: LeanCode.PLATFORM_UNSUPPORTED,
}


# More exact than the status they come with.
_REFUSALS: Mapping[str, LeanCode] = {
    DialectRefusal.IMPORT_UNAVAILABLE: LeanCode.IMPORT_UNAVAILABLE,
    DialectRefusal.COMPILER_TRUST: LeanCode.COMPILER_TRUST,
    DialectRefusal.PLACEHOLDER: LeanCode.UNFINISHED,
    CheckRefusal.KERNEL: LeanCode.KERNEL_REFUSED,
    CheckRefusal.KERNEL_GAVE_UP: LeanCode.KERNEL_GAVE_UP,
    CheckRefusal.NO_DIAGNOSTIC: LeanCode.NO_DIAGNOSTIC,
    CheckRefusal.NO_TARGET: LeanCode.TARGET_MISSING,
    CheckRefusal.SECOND_KERNEL: LeanCode.SECOND_KERNEL_REFUSED,
    CheckRefusal.UNFINISHED: LeanCode.UNFINISHED,
    StopReason.KILLED: LeanCode.LEAN_KILLED,
    StopReason.DID_NOT_RUN: LeanCode.LEAN_DID_NOT_RUN,
    StopReason.OUT_OF_MEMORY: LeanCode.OUT_OF_MEMORY,
}


class _NotRun(Exception):
    def __init__(self, code: LeanCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class LeanSelection:
    """Paths named for one command. ``None`` takes the choice in Notebook settings."""

    lean: Path | None = None
    project: Path | None = None


def _settings() -> Path | None:
    """The Notebook settings folder, or None before the notebook has ever been opened."""
    if "SYNTH_NOTEBOOK_STATE" not in os.environ and not os.path.lexists(
        notebook_runtime.default_owner_dir()
    ):
        return None
    return notebook_runtime.resolve_owner_dir(create=False)


def _executable(selected: Path | None, settings: Path | None) -> Path:
    if selected is not None:
        installed = installed_lean(selected, Path.home() / ".elan")
        return notebook_runtime.validate_lean_path(installed)
    found = notebook_runtime.resolve_lean(owner=settings)
    if found.executable is not None:
        return found.executable
    if found.error is not None:
        raise _NotRun(LeanCode.LEAN_INVALID, f"{found.display_path}: {found.error}")
    raise _NotRun(LeanCode.LEAN_NOT_CONFIGURED, "no Lean is selected or installed. Choose one in Notebook settings, or name it with --lean")


def _project(selected: Path | None, settings: Path | None) -> LeanProject | None:
    if selected is None and settings is not None:
        configured = notebook_runtime.load_toolchain_config(settings).lean_project
        selected = Path(configured) if configured is not None else None
    if selected is None:
        return None
    try:
        return open_project(validate_lean_project(selected))
    except (LeanProjectError, LeanToolchainError, notebook_runtime.RuntimeConfigError) as exc:
        raise _NotRun(LeanCode.PROJECT_INVALID, str(exc)) from exc


def _check_pin(pin: LeanPin, build: LeanBuild, project: LeanProject | None) -> None:
    release = release_of(pin.lean)
    if release is None:
        raise _NotRun(LeanCode.PIN_UNREADABLE, f"package pins {pin.lean!r}, not a Lean release")
    if release != build.version:
        raise _NotRun(
            LeanCode.RELEASE_MISMATCH,
            f"package pins Lean {release}; selected Lean is {build.version}",
        )
    if pin.mathlib_revision is None or project is None:
        return
    found = project.revisions.get("mathlib")
    if found != pin.mathlib_revision:
        raise _NotRun(
            LeanCode.MATHLIB_MISMATCH,
            f"package pins mathlib {pin.mathlib_revision}; the Lean project has {found}",
        )


def _check_libraries(inputs: LeanInputs, build: LeanBuild) -> None:
    """Lean refuses modules another build compiled, but only with an unspecific error."""
    for data in inputs.files.values():
        for module in imported_modules(data):
            compiled = find_module(inputs.compiled_roots, module)
            if compiled is not None and (found := read_build(compiled)) != build:
                raise _NotRun(
                    LeanCode.LIBRARY_MISMATCH,
                    f"{module} was compiled by Lean {found.version} ({found.commit}); "
                    f"selected Lean is {build.version} ({build.commit})",
                )


def _inputs(sources: LeanSources, file: str, project: LeanProject | None) -> LeanInputs:
    """``file`` and what it imports. Neither the solution nor the target can see the other."""
    other = {SOLUTION: TARGET, TARGET: SOLUTION}[file]
    files = {name: data for name, data in sources.files.items() if name != other}
    order = import_order(file, "", files.get)
    names = [module_name("", name) for name in order]
    roots = visible_roots(project, names) if project is not None else ()
    return LeanInputs({name: files[name] for name in order}, order, "", roots)


def lean_code(outcome: CheckOutcome) -> LeanCode:
    if outcome.refusal is not None and outcome.refusal.code in _REFUSALS:
        return _REFUSALS[outcome.refusal.code]
    return _CODES[outcome.status]


def _detail(outcome: CheckOutcome) -> str:
    if outcome.status is CheckStatus.STATEMENT_DIFFERS and outcome.reference is not None:
        return f"{outcome.reference.difference} is not the same as in the approved target"
    if outcome.status is CheckStatus.CHECKED:
        return ""
    text = outcome.refusal.detail if outcome.refusal is not None else outcome.diagnostics
    return text if len(text) <= _DETAIL_CHARACTERS else f"{text[:_DETAIL_CHARACTERS]}\n[cut]"


class NotebookLean:
    """The one checker behind every econ replay verdict."""

    def __init__(self, selection: LeanSelection | None = None) -> None:
        self._selection = selection or LeanSelection()

    def check(self, sources: LeanSources, staging: Path) -> LeanFinding:
        try:
            return self._check(sources, staging)
        except _NotRun as exc:
            return LeanFinding(exc.code, exc.detail)
        except LeanProjectError as exc:
            return LeanFinding(LeanCode.PROJECT_INVALID, str(exc))
        except (notebook_runtime.RuntimeConfigError, LeanToolchainError) as exc:
            return LeanFinding(LeanCode.LEAN_INVALID, str(exc))
        except TheoryError as exc:
            return LeanFinding(LeanCode.SOURCE_REFUSED, str(exc))
        except OSError as exc:
            return LeanFinding(LeanCode.LEAN_DID_NOT_RUN, f"{type(exc).__name__}: {exc.strerror}")

    def _check(self, sources: LeanSources, staging: Path) -> LeanFinding:
        settings = _settings()
        executable = _executable(self._selection.lean, settings)
        project = _project(self._selection.project, settings)
        build = library_build(executable)
        _check_pin(sources.pin, build, project)
        inputs = _inputs(sources, SOLUTION, project)
        reference = _inputs(sources, TARGET, project) if TARGET in sources.files else None
        for each in filter(None, (inputs, reference)):
            _check_libraries(each, build)
        outcome = run_check(
            CheckRequest(
                inputs=inputs,
                target=sources.theorem,
                executable=executable,
                owner=staging.resolve(strict=True),
                cancel=staging / "cancel",
                timeout_seconds=_CHECK_SECONDS,
                allowed_axioms=_AXIOMS,
                reference=reference,
            )
        )
        identity = LeanIdentity(
            build.version,
            build.commit,
            project.manifest_sha256 if project is not None else None,
            project.revisions.get("mathlib") if project is not None else None,
        )
        return LeanFinding(
            lean_code(outcome),
            _detail(outcome),
            identity,
            outcome.axioms,
            outcome.verified_statement,
            outcome.reference.statement if outcome.reference is not None else None,
        )
