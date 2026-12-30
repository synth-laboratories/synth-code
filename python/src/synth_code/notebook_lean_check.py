"""One Lean check: screen, compile in confinement, replay through the kernel, read axioms.

Where the installation has a second kernel, that one then judges the same declaration. A proof that
it refuses is not shown as one; a second kernel that is absent or was stopped changes nothing.

A check ends in one of three ways, and the status says which. ``CHECKED`` is a proof. ``FAILED``,
``REFUSED``, ``UNAPPROVED_AXIOMS`` and ``STATEMENT_DIFFERS`` each rest on something Lean or the
screen said about the source. Every other status means that nothing is known about it.
"""

from __future__ import annotations

import re
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_assumptions import (
    Assumptions,
    WitnessReport,
    WitnessTarget,
    WitnessVerdict,
    witness_argument,
)
from .notebook_lean_lexer import TheoryError
from .notebook_lean_project import find_module
from .notebook_lean_screen import DialectError, declares_notation
from .notebook_lean_second import (
    SecondKernelReport,
    SecondReason,
    SecondRequest,
    SecondResult,
    judge_again,
)
from .notebook_lean_verifier import (
    PROGRAM,
    KernelRefusal,
    KernelReport,
    NoTarget,
    ReferenceReport,
    VerifierError,
    decode_report,
)
from .notebook_lean_worker import SANDBOX, LeanStopped, StopReason, run_lean
from .notebook_theory_source import check_dialect, module_name

__all__ = (
    "CheckOutcome",
    "CheckRefusal",
    "CheckRequest",
    "CheckStatus",
    "LeanInputs",
    "Refusal",
    "StatementForm",
    "run_check",
    "warns_of_placeholder",
)

# Lean places every error about a source. An ending without one, such as a full disk, is not about
# the source, and neither is a kernel that gave up before it reached an answer.
_PLACED_ERROR = re.compile(r"(?m)^[^\n]+:\d+:\d+: error(?:\([\w.]+\))?: ")
_KERNEL_GAVE_UP = re.compile(
    r"\(kernel\) (?:deep recursion|deterministic timeout|excessive memory|interrupted)"
)
# Lean 4.36 puts the word in backticks, older versions in quotes. `admit` is reported as `sorry` too.
_PLACEHOLDER_WARNING = re.compile(r"declaration uses (?:`sorry`|'sorry')")
_LIMITS = frozenset({StopReason.CANCELLED, StopReason.TIME_LIMIT, StopReason.OUTPUT_LIMIT, StopReason.OUT_OF_MEMORY})


def warns_of_placeholder(diagnostics: str) -> bool:
    """Lean said that a declaration it compiled has no whole proof. Its silence proves nothing: a source can turn
    the warning off."""
    return _PLACEHOLDER_WARNING.search(diagnostics) is not None


class CheckRefusal(StrEnum):
    """Codes of this module. The screen and the worker have their own."""

    KERNEL = "lean_kernel_refused"
    KERNEL_GAVE_UP = "lean_kernel_gave_up"
    NO_DIAGNOSTIC = "lean_ended_without_diagnostic"
    NO_TARGET = "lean_target_missing"
    SECOND_KERNEL = "lean_second_kernel_refused"
    UNFINISHED = "lean_unfinished_proof"
    WITNESS_DIFFERS = "lean_witness_statement_differs"
    WITNESS_UNIVERSES = "lean_witness_universes_differ"
    WITNESS_NOT_NEEDED = "lean_witness_not_needed"
    WITNESS_NO_THEOREM = "lean_witness_theorem_missing"
    WITNESS_UNREAD = "lean_witness_unread"


_WITNESS_REFUSALS: Mapping[WitnessVerdict, CheckRefusal] = {
    WitnessVerdict.STATEMENT_DIFFERS: CheckRefusal.WITNESS_DIFFERS,
    WitnessVerdict.UNIVERSES_DIFFER: CheckRefusal.WITNESS_UNIVERSES,
    WitnessVerdict.NOT_NEEDED: CheckRefusal.WITNESS_NOT_NEEDED,
    WitnessVerdict.NO_THEOREM: CheckRefusal.WITNESS_NO_THEOREM,
    WitnessVerdict.UNREAD: CheckRefusal.WITNESS_UNREAD,
}


class CheckStatus(StrEnum):
    UNAVAILABLE = "unavailable"
    REFUSED = "refused"
    LIMITED = "limited"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"
    UNAPPROVED_AXIOMS = "unapproved_axioms"
    REFERENCE_FAILED = "reference_failed"
    STATEMENT_DIFFERS = "statement_differs"
    CHECKED = "checked"


class StatementForm(StrEnum):
    """How ``verified_statement`` was printed."""

    DISPLAY = "display"
    # Without library or source notation, which a submitted module could redefine.
    KERNEL = "kernel"


@dataclass(frozen=True, slots=True)
class LeanInputs:
    """Reviewed source files, the order to compile them in, and the libraries they may use."""

    files: Mapping[str, bytes]
    order: tuple[str, ...]
    module_root: str
    compiled_roots: tuple[Path, ...]

    def modules(self) -> dict[str, str]:
        return {module_name(self.module_root, file): file for file in self.order}


@dataclass(frozen=True, slots=True)
class CheckRequest:
    inputs: LeanInputs
    target: str
    executable: Path
    owner: Path
    cancel: Path
    timeout_seconds: int
    allowed_axioms: frozenset[str]
    # Sources whose last file states the same target. The proof there is never used.
    reference: LeanInputs | None = None
    # Theorems whose assumptions the target is to show can hold. Their files are among the inputs.
    witness_of: tuple[WitnessTarget, ...] = ()

    def __post_init__(self) -> None:
        """Shared files compile once, so the two sides must mean the same bytes by them."""
        shared = self.reference.files if self.reference is not None else {}
        for file, content in shared.items():
            if self.inputs.files.get(file, content) != content:
                raise ValueError(f"{file} differs between the submission and the reference")
        for theorem in self.witness_of:
            if theorem.file not in self.inputs.order:
                raise ValueError(f"{theorem.file} is not among the sources of its witness")


@dataclass(frozen=True, slots=True)
class Refusal:
    code: str
    detail: str


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    status: CheckStatus
    diagnostics: str = ""
    compiler_version: str | None = None
    axioms: tuple[str, ...] = ()
    verified_statement: str | None = None
    statement_form: StatementForm | None = None
    reference: ReferenceReport | None = None
    refusal: Refusal | None = None
    assumptions: Assumptions | None = None
    witness_of: tuple[WitnessReport, ...] = ()
    # None when the check ended before there was a proof to judge again.
    second_kernel: SecondKernelReport | None = None

    def to_record(self) -> dict[str, object]:
        record: dict[str, object] = {
            "status": str(self.status),
            "compiler_version": self.compiler_version,
            "diagnostics": self.diagnostics,
            "axioms": list(self.axioms),
            "resolved_question": False,
        }
        if self.verified_statement is not None and self.statement_form is not None:
            record["verified_statement"] = self.verified_statement
            record["verified_statement_form"] = str(self.statement_form)
        if self.assumptions is not None:
            record["assumptions"] = self.assumptions.to_record()
        if self.refusal is not None:
            record["refusal"] = {"code": self.refusal.code, "detail": self.refusal.detail}
        if self.second_kernel is not None:
            record["second_kernel"] = self.second_kernel.to_record()
        return record


class _Ended(Exception):
    """A step finished the check early."""

    def __init__(self, outcome: CheckOutcome) -> None:
        self.outcome = outcome
        super().__init__(outcome.status)


class _Session:
    """The staged copy of one check. Every step draws on the same time limit."""

    def __init__(self, request: CheckRequest, staged: Path) -> None:
        self.request = request
        self.staged = staged
        self.module_folder = staged / request.inputs.module_root
        self.deadline = time.monotonic() + request.timeout_seconds
        self.version: str | None = None
        self.diagnostics: list[str] = []
        self.compiled: set[str] = set()
        for file, content in request.inputs.files.items():
            self.write(file, content)

    def write(self, file: str, content: bytes) -> None:
        destination = self.staged / file
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    def program(self, text: str) -> str:
        """Write a program of ours where nothing a source compiled to can already be waiting."""
        file = self.fresh("Main.lean")
        file.write_text(text, encoding="utf-8")
        return str(file.relative_to(self.staged))

    def fresh(self, name: str) -> Path:
        """A path of ours where nothing can already be waiting."""
        return Path(tempfile.mkdtemp(prefix="notebook-", dir=self.staged)) / name

    def step(self, *arguments: str, on_failure: CheckStatus, import_staged: bool = True) -> str:
        """Run Lean once and return its output, or raise ``_Ended`` with the check's outcome."""
        result = run_lean(
            self.request.executable,
            self.staged,
            ("-t", "0", "-j", "1", *arguments),
            max(0, int(self.deadline - time.monotonic())),
            cancel=self.request.cancel,
            memory_bytes=LIMITS.notebook_lean_trial_memory_bytes,
            module_folder=self.module_folder if import_staged else None,
            compiled_roots=self.request.inputs.compiled_roots,
        )
        if isinstance(result, LeanStopped):
            limited = result.reason in _LIMITS
            status = CheckStatus.LIMITED if limited else CheckStatus.UNCONFIRMED
            raise self.ended(status, result.detail, Refusal(str(result.reason), result.detail))
        if result.code != 0:
            raise self.failed(result.output, on_failure)
        return result.output

    def failed(self, output: str, on_failure: CheckStatus) -> _Ended:
        """``FAILED`` needs an error that Lean placed in the source."""
        if on_failure is not CheckStatus.FAILED:
            return self.ended(on_failure, output)
        if _KERNEL_GAVE_UP.search(output):
            code = CheckRefusal.KERNEL_GAVE_UP
        elif not _PLACED_ERROR.search(output):
            code = CheckRefusal.NO_DIAGNOSTIC
        else:
            return self.ended(CheckStatus.FAILED, output)
        return self.ended(CheckStatus.UNCONFIRMED, output, Refusal(str(code), output))

    def compile(self, inputs: LeanInputs, *, on_failure: CheckStatus) -> list[str]:
        """Compile what is not compiled yet and return the messages Lean printed."""
        printed = []
        for file in inputs.order:
            if file not in self.compiled:
                printed.append(
                    self.step(
                        f"--root={self.module_folder}",
                        "-o",
                        _compiled(file),
                        file,
                        on_failure=on_failure,
                    )
                )
                self.compiled.add(file)
        return printed

    def ended(self, status: CheckStatus, detail: str, refusal: Refusal | None = None) -> _Ended:
        text = "\n".join(filter(None, [*self.diagnostics, detail]))
        return _Ended(CheckOutcome(status, text, compiler_version=self.version, refusal=refusal))


def _compiled(file: str) -> str:
    return file.removesuffix(".lean") + ".olean"


def _staged(inputs: LeanInputs) -> list[str]:
    return [f"{module}={_compiled(file)}" for module, file in inputs.modules().items()]


def _statement(session: _Session, report: KernelReport) -> tuple[str, StatementForm]:
    """The statement Lean stored, with library notation when nothing submitted can alter it."""
    inputs, target = session.request.inputs, session.request.target
    sources = (content.decode("utf-8") for content in inputs.files.values())
    if report.private or any(declares_notation(text) for text in sources):
        return f"{target} : {report.statement}", StatementForm.KERNEL
    module = module_name(inputs.module_root, inputs.order[-1])
    program = session.program(f"import {module}\nset_option pp.fullNames true\n#check {target}\n")
    printed = session.step(program, on_failure=CheckStatus.UNCONFIRMED)
    return printed.strip(), StatementForm.DISPLAY


def _kernel_refused(session: _Session, refused: KernelRefusal) -> _Ended:
    if _KERNEL_GAVE_UP.search(refused.reason):
        status, code = CheckStatus.UNCONFIRMED, CheckRefusal.KERNEL_GAVE_UP
    else:
        status, code = CheckStatus.FAILED, CheckRefusal.KERNEL
    return session.ended(status, refused.reason, Refusal(str(code), refused.reason))


def _judge_again(session: _Session, stated: Path) -> SecondKernelReport:
    """Has its own time limit: the time that Lean was given stays Lean's."""
    request, inputs = session.request, session.request.inputs
    return judge_again(
        SecondRequest(
            executable=request.executable,
            staged=session.staged,
            modules={module: session.staged / _compiled(file) for module, file in inputs.modules().items()},
            compiled_roots=inputs.compiled_roots,
            stated=stated,
            permitted=request.allowed_axioms,
            retain_export=(
                request.owner / "doppio-latest.ndjson"
                if (request.owner / "doppio-tool.json").is_file()
                else None
            ),
            cancel=request.cancel,
        )
    )


def _check_staged(session: _Session) -> CheckOutcome:
    request, inputs = session.request, session.request.inputs
    session.version = session.step("--version", on_failure=CheckStatus.UNAVAILABLE).strip()
    session.diagnostics += session.compile(inputs, on_failure=CheckStatus.FAILED)
    staged = _staged(inputs)
    if (reference := request.reference) is not None:
        # The screen refuses an import of these files. They are also absent until now.
        for file, content in reference.files.items():
            session.write(file, content)
        session.compile(reference, on_failure=CheckStatus.REFERENCE_FAILED)
        staged += ["--reference", *_staged(reference)]
    stated = session.fresh("statement.json")
    replay = session.step(
        "--run",
        session.program(PROGRAM),
        "--shape",
        str(stated.relative_to(session.staged)),
        request.target,
        *(witness_argument(module_name(inputs.module_root, item.file), item.name) for item in request.witness_of),
        *staged,
        on_failure=CheckStatus.UNCONFIRMED,
        import_staged=False,
    )
    try:
        report = decode_report(replay)
    except VerifierError as exc:
        refusal = Refusal(exc.code, str(exc))
        raise session.ended(CheckStatus.UNCONFIRMED, str(exc), refusal) from exc
    if isinstance(report, NoTarget):
        refusal = Refusal(str(CheckRefusal.NO_TARGET), report.reason)
        raise session.ended(CheckStatus.UNCONFIRMED, report.reason, refusal)
    if isinstance(report, KernelRefusal):
        raise _kernel_refused(session, report)
    statement, form = _statement(session, report)
    diagnostics = "\n".join(filter(None, session.diagnostics))
    refusal = second = None
    if set(report.axioms) - request.allowed_axioms:
        status = CheckStatus.UNAPPROVED_AXIOMS
    elif report.unfinished:
        # Read from the compiled modules: Lean can be told not to print its warning.
        status = CheckStatus.UNAPPROVED_AXIOMS
        names = f"unfinished: {', '.join(report.unfinished)}"
        refusal = Refusal(str(CheckRefusal.UNFINISHED), names)
    elif report.reference is not None and report.reference.difference is not None:
        status = CheckStatus.STATEMENT_DIFFERS
    elif failed := [item for item in report.witness_of if item.verdict is not WitnessVerdict.HOLDS]:
        # The theorem is proved, but it is not the witness it was linked as.
        status = CheckStatus.REFUSED
        detail = "\n".join(item.detail for item in failed)
        refusal = Refusal(str(_WITNESS_REFUSALS[failed[0].verdict]), detail)
        diagnostics = "\n".join(filter(None, [diagnostics, detail]))
    else:
        status = CheckStatus.CHECKED
        second = _judge_again(session, stated)
        if second.reason is SecondReason.CANCELLED:
            detail = "Check cancelled"
            raise session.ended(CheckStatus.LIMITED, detail, Refusal(str(StopReason.CANCELLED), detail))
        if second.result is SecondResult.REFUSED:
            status = CheckStatus.UNCONFIRMED
            detail = f"{second.kernel} {second.version} refused what Lean accepted: {second.detail}"
            refusal = Refusal(str(CheckRefusal.SECOND_KERNEL), detail)
            diagnostics = "\n".join(filter(None, [diagnostics, detail]))
    return CheckOutcome(
        status,
        diagnostics,
        compiler_version=session.version,
        axioms=report.axioms,
        verified_statement=statement,
        statement_form=form,
        reference=report.reference,
        refusal=refusal,
        assumptions=report.assumptions,
        witness_of=report.witness_of,
        second_kernel=second,
    )


def _screen(inputs: LeanInputs) -> None:
    check_dialect(
        {name: (file, inputs.files[file]) for name, file in inputs.modules().items()},
        compiled=lambda module: find_module(inputs.compiled_roots, module) is not None,
    )


def run_check(request: CheckRequest) -> CheckOutcome:
    if sys.platform != "darwin" or not SANDBOX.is_file():
        return CheckOutcome(CheckStatus.UNAVAILABLE)
    try:
        for inputs in filter(None, (request.inputs, request.reference)):
            _screen(inputs)
    except TheoryError as exc:
        code = str(exc.code) if isinstance(exc, DialectError) else "lean_source_unreadable"
        return CheckOutcome(CheckStatus.REFUSED, str(exc), refusal=Refusal(code, str(exc)))
    with tempfile.TemporaryDirectory(prefix="lean-check-", dir=request.owner) as folder:
        try:
            return _check_staged(_Session(request, Path(folder)))
        except _Ended as ended:
            return ended.outcome
