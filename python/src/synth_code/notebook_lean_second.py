"""A second, independent kernel over a declaration that Lean's own kernel has accepted.

Some Lean installations carry Nanoda, a kernel written apart from Lean's, and the exporter that
writes compiled declarations for it. The export is made here from the freshly compiled modules, of
the target and what it rests on. Nanoda judges it only when it states what Lean stored.

The four results stay apart. ``REFUSED`` means that the two kernels disagree, or that the export is
not of the statement Lean checked. ``NOT_AVAILABLE`` and ``STOPPED`` say nothing about the proof.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .limits import LIMITS
from .notebook_lean_export import (
    ExportError,
    StoredStatement,
    export_statement,
    exporter_version,
    stored_statement,
)
from .notebook_lean_project import OLEAN_PARTS
from .notebook_lean_worker import Bounds, LeanExit, LeanStopped, StopReason, run_confined

__all__ = (
    "SecondIdentity",
    "SecondKernelReport",
    "SecondReason",
    "SecondRequest",
    "SecondResult",
    "judge_again",
    "judge_export",
    "second_identity",
)

_KERNEL = "Nanoda"
_KERNEL_FILE = "nanoda_bin"
_EXPORTER_FILE = "leanexport"
_VERSION = re.compile(r"\Ananoda_bin (\d+\.\d+\.\d+\S*)\n")
_ACCEPTED = re.compile(r"^Checked [1-9]\d* declarations with no errors$", re.MULTILINE)
_AXIOM = re.compile(r'^Error: export file declares unpermitted axiom "(.+)"$', re.MULTILINE)
_UNSUPPORTED = re.compile(r"^Error: export format version is (?:greater|less) than .*$", re.MULTILINE)
# A file it could not use, which says nothing about the proof.
_NO_FILE = re.compile(r"^Error: .*\bOs \{ code: \d+.*$", re.MULTILINE)
# 1 is an error it reports, 101 a Rust panic: how Nanoda ends on a term that does not type.
_KERNEL_CODES = frozenset({0, 1, 101})
_DETAIL_CHARACTERS = LIMITS.notebook_lean_second_detail_chars


class SecondResult(StrEnum):
    AGREED = "agreed"
    REFUSED = "refused"
    NOT_AVAILABLE = "not_available"
    STOPPED = "stopped"


class SecondReason(StrEnum):
    """Why the second kernel did not agree."""

    KERNEL = "second_kernel_refused"
    AXIOM = "second_kernel_axiom_not_permitted"
    STATEMENT = "second_kernel_statement_differs"

    NOT_INSTALLED = "second_kernel_not_installed"
    CHANGED = "second_kernel_changed"
    NOT_EXPORTED = "second_kernel_export_failed"
    FORMAT = "second_kernel_format_unsupported"
    NO_ANSWER = "second_kernel_no_answer"

    CANCELLED = "second_kernel_cancelled"
    TIME = "second_kernel_time_limit"
    MEMORY = "second_kernel_memory_limit"
    SIZE = "second_kernel_export_limit"
    KILLED = "second_kernel_killed"


_RESULTS: Mapping[SecondReason, SecondResult] = {
    SecondReason.KERNEL: SecondResult.REFUSED,
    SecondReason.AXIOM: SecondResult.REFUSED,
    SecondReason.STATEMENT: SecondResult.REFUSED,
    SecondReason.NOT_INSTALLED: SecondResult.NOT_AVAILABLE,
    SecondReason.CHANGED: SecondResult.NOT_AVAILABLE,
    SecondReason.NOT_EXPORTED: SecondResult.NOT_AVAILABLE,
    SecondReason.FORMAT: SecondResult.NOT_AVAILABLE,
    SecondReason.NO_ANSWER: SecondResult.NOT_AVAILABLE,
    SecondReason.CANCELLED: SecondResult.STOPPED,
    SecondReason.TIME: SecondResult.STOPPED,
    SecondReason.MEMORY: SecondResult.STOPPED,
    SecondReason.SIZE: SecondResult.STOPPED,
    SecondReason.KILLED: SecondResult.STOPPED,
}
_STOPS: Mapping[StopReason, SecondReason] = {
    StopReason.CANCELLED: SecondReason.CANCELLED,
    StopReason.TIME_LIMIT: SecondReason.TIME,
    StopReason.OUT_OF_MEMORY: SecondReason.MEMORY,
    StopReason.OUTPUT_LIMIT: SecondReason.SIZE,
    StopReason.KILLED: SecondReason.KILLED,
}
_STOP_WORDS: Mapping[SecondReason, str] = {
    SecondReason.CANCELLED: "cancelled",
    SecondReason.TIME: "time limit",
    SecondReason.MEMORY: "memory limit",
    SecondReason.SIZE: "export size limit",
    SecondReason.KILLED: "ended by the system",
}


@dataclass(frozen=True, slots=True)
class SecondIdentity:
    """Content digests of the two programs. They stand outside the digest of the Lean library."""

    kernel_sha256: str
    exporter_sha256: str

    def to_record(self) -> dict[str, str]:
        return {"kernel_sha256": self.kernel_sha256, "exporter_sha256": self.exporter_sha256}


@dataclass(frozen=True, slots=True)
class SecondKernelReport:
    result: SecondResult
    reason: SecondReason | None = None
    detail: str = ""
    kernel: str | None = None
    version: str | None = None
    exporter: str | None = None
    identity: SecondIdentity | None = None
    statement_sha256: str | None = None
    elapsed_seconds: float | None = None
    export_sha256: str | None = None
    theorem_name: str | None = None

    def to_record(self) -> dict[str, object]:
        return {
            "result": str(self.result),
            "reason": str(self.reason) if self.reason is not None else None,
            "detail": self.detail,
            "kernel": self.kernel,
            "version": self.version,
            "exporter": self.exporter,
            "identity": self.identity.to_record() if self.identity is not None else None,
            "statement_sha256": self.statement_sha256,
            "export_sha256": self.export_sha256,
            "theorem_name": self.theorem_name,
            "elapsed_seconds": self.elapsed_seconds,
        }


@dataclass(frozen=True, slots=True)
class SecondRequest:
    """``modules`` are compiled files by module name, the target's last. ``stated`` is what the
    verifier wrote about the statement it stored."""

    executable: Path
    staged: Path
    modules: Mapping[str, Path]
    compiled_roots: tuple[Path, ...]
    stated: Path
    permitted: frozenset[str]
    cancel: Path
    seconds: int = LIMITS.notebook_lean_second_seconds
    memory_bytes: int = LIMITS.notebook_lean_second_memory_bytes
    retain_export: Path | None = None


class _Ended(Exception):
    def __init__(self, reason: SecondReason, detail: str) -> None:
        shown = detail if len(detail) <= _DETAIL_CHARACTERS else detail[: _DETAIL_CHARACTERS - 1] + "…"
        self.reason, self.detail = reason, shown
        super().__init__(f"{reason}: {detail}")


def _program_digest(program: Path) -> str | None:
    if program.is_symlink() or not program.is_file():
        return None
    with program.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def second_identity(executable: Path) -> SecondIdentity | None:
    """The second kernel and exporter beside ``executable``, or None unless both are there."""
    kernel = _program_digest(executable.with_name(_KERNEL_FILE))
    exporter = _program_digest(executable.with_name(_EXPORTER_FILE))
    return SecondIdentity(kernel, exporter) if kernel and exporter else None


class _Run:
    """The steps of one judgment. They share one time limit and one new folder."""

    def __init__(self, request: SecondRequest) -> None:
        self.request = request
        self.deadline = time.monotonic() + request.seconds
        self.folder = Path(tempfile.mkdtemp(prefix="second-", dir=request.staged))
        self.version: str | None = None
        self.exporter: str | None = None
        self.statement: str | None = None

    def run(
        self,
        program: str,
        arguments: Sequence[str],
        *,
        environment: Mapping[str, str] | None = None,
        stdout: Path | None = None,
        own_codes: frozenset[int] = frozenset({0, 1}),
    ) -> LeanExit:
        """Run one program to its own end, or raise with what stopped it."""
        ended = run_confined(
            self.request.executable.with_name(program),
            self.request.staged,
            arguments,
            Bounds(
                max(0, int(self.deadline - time.monotonic())),
                LIMITS.notebook_lean_second_export_bytes_max,
                self.request.memory_bytes,
            ),
            cancel=self.request.cancel,
            environment=environment or {},
            compiled_roots=self.request.compiled_roots,
            stdout=stdout,
            own_codes=own_codes,
        )
        if isinstance(ended, LeanStopped):
            reason = _STOPS.get(ended.reason)
            if reason is None:
                raise _Ended(SecondReason.NO_ANSWER, ended.detail)
            raise _Ended(reason, f"{program}: {_STOP_WORDS[reason]}")
        return ended

    def read_version(self) -> None:
        found = _VERSION.match(self.run(_KERNEL_FILE, ("--help",)).output)
        if found is None:
            raise _Ended(SecondReason.NO_ANSWER, f"{_KERNEL_FILE} names no version")
        self.version = found.group(1)

    def export(self, stored: StoredStatement) -> Path:
        """Write the target and what it rests on. Only our compiled files stand beside the libraries,
        so nothing that a source left in the staging folder can take a library's place."""
        own = self.folder / "modules"
        for module, compiled in self.request.modules.items():
            place = own / module.replace(".", "/")
            place.parent.mkdir(parents=True, exist_ok=True)
            for suffix in OLEAN_PARTS:
                part = compiled.with_name(compiled.name.removesuffix(".olean") + suffix)
                if part.is_file():
                    shutil.copyfile(part, place.with_name(place.name + suffix))
        file = self.folder / "export.ndjson"
        roots = (own, *self.request.compiled_roots)
        ended = self.run(
            _EXPORTER_FILE,
            (next(reversed(self.request.modules)), "--", stored.name),
            environment={
                # Without it the exporter would start Lean to ask, and it may start no program.
                "LEAN_SYSROOT": str(self.request.executable.parent.parent),
                "LEAN_PATH": ":".join(map(str, roots)),
            },
            stdout=file,
        )
        # The exporter ends with 0 after it could not find a declaration, and says so.
        if ended.code != 0 or ended.output.strip():
            raise _Ended(SecondReason.NOT_EXPORTED, ended.output.strip() or "the exporter ended with an error")
        return file

    def judge(self, file: Path, stored: StoredStatement) -> None:
        """Return only when the second kernel accepted the same statement."""
        try:
            self.statement = export_statement(file)
            self.exporter = exporter_version(file)
        except ExportError as exc:
            raise _Ended(SecondReason.STATEMENT, str(exc)) from exc
        if self.statement != stored.sha256:
            raise _Ended(SecondReason.STATEMENT, f"the export does not state what Lean stored for {stored.name}")
        printed = self.folder / "declaration.txt"
        printed.touch()
        config = self.folder / "nanoda.json"
        config.write_text(json.dumps(_configuration(file, printed, stored.name, self.request.permitted)))
        ended = self.run(_KERNEL_FILE, (str(config),), own_codes=_KERNEL_CODES)
        if ended.code != 0:
            raise _refusal(ended)
        # It prints the target only when its own environment holds it.
        if not _ACCEPTED.search(ended.output) or not printed.stat().st_size:
            raise _Ended(SecondReason.NO_ANSWER, ended.output.strip() or "it ended without an answer")


def _configuration(export: Path, printed: Path, target: str, permitted: frozenset[str]) -> dict[str, object]:
    """Every setting that could admit more is written out, so that no default decides."""
    return {
        "export_file_path": str(export),
        "use_stdin": False,
        "permitted_axioms": sorted(permitted),
        "unpermitted_axiom_hard_error": True,
        "unsafe_permit_all_axioms": False,
        "nat_extension": True,
        "string_extension": True,
        "pp_declars": [target],
        "pp_output_path": str(printed),
        "pp_to_stdout": False,
        "print_success_message": True,
    }


def _refusal(ended: LeanExit) -> _Ended:
    text = ended.output.strip()
    if (axiom := _AXIOM.search(text)) is not None:
        # The export holds only what the target rests on, and Lean's kernel found no such axiom there.
        return _Ended(SecondReason.AXIOM, f"{axiom.group(1)} is not permitted")
    if (unsupported := _UNSUPPORTED.search(text)) is not None:
        return _Ended(SecondReason.FORMAT, unsupported.group())
    if (missing := _NO_FILE.search(text)) is not None:
        return _Ended(SecondReason.NO_ANSWER, missing.group())
    return _Ended(SecondReason.KERNEL, text or f"it ended with {ended.code}")


def _retain(destination: Path, source: Path) -> None:
    """One private, replaceable copy. Only its digest in the theory receipt authorizes reuse."""
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            with source.open("rb") as export:
                shutil.copyfileobj(export, stream)
            stream.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def _judged(request: SecondRequest, export: Path | None) -> SecondKernelReport:
    started = time.monotonic()
    identity = second_identity(request.executable)
    if identity is None:
        reason = SecondReason.NOT_INSTALLED
        return SecondKernelReport(_RESULTS[reason], reason, "this Lean installation has no second kernel")
    run = _Run(request)
    result, reason, detail = SecondResult.AGREED, None, ""
    digest = name = None
    try:
        run.read_version()
        try:
            stored = stored_statement(request.stated)
        except ExportError as exc:
            raise _Ended(SecondReason.NOT_EXPORTED, str(exc)) from exc
        file = export if export is not None else run.export(stored)
        # Only a fresh export of the staged modules can be reused for Doppio.
        staged_digest = None
        if export is None and file.stat().st_size <= LIMITS.doppio_export_bytes_max:
            with file.open("rb") as stream:
                staged_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        run.judge(file, stored)
        if second_identity(request.executable) != identity:
            raise _Ended(SecondReason.CHANGED, "the second kernel changed during the check")
        if staged_digest is not None:
            with file.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != staged_digest:
                    raise _Ended(SecondReason.CHANGED, "the staged export changed during the check")
            digest, name = staged_digest, stored.name
            if request.retain_export is not None:
                try:
                    _retain(request.retain_export, file)
                except OSError as exc:
                    # Retention is optional. A matching explicit copy remains usable.
                    detail = f"could not retain the Doppio export: {exc.strerror}"
    except OSError as exc:
        reason = SecondReason.NOT_EXPORTED
        result, detail = _RESULTS[reason], str(exc)
        digest = name = None
    except _Ended as ended:
        result, reason, detail = _RESULTS[ended.reason], ended.reason, ended.detail
    finally:
        shutil.rmtree(run.folder)
    return SecondKernelReport(
        result,
        reason,
        detail,
        _KERNEL,
        run.version,
        run.exporter,
        identity,
        run.statement,
        round(time.monotonic() - started, 3),
        digest,
        name,
    )


def judge_again(request: SecondRequest) -> SecondKernelReport:
    """Export the target of a check and let the second kernel judge it."""
    return _judged(request, None)


def judge_export(request: SecondRequest, export: Path) -> SecondKernelReport:
    """Judge an export that is already there, below ``request.staged``, by the same rules."""
    return _judged(request, export)
