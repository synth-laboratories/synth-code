"""Replay a package's proof with Lean and report exactly what that run established.

A verdict comes only from a :class:`LeanChecker`. It compiles the sources, has the kernel
replay every declaration, reads the axioms, and compares the proved statement with the approved
target as kernel terms. This module has no checker of its own: the host supplies one, and a run
that could not happen is ``not_replayed``.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from .synth_econ_archive import verify_archive as _verify_archive
from .synth_econ_project import SHA, EconError, Project, Role, digest, encode

__all__ = [
    "CONTROLS",
    "RECEIPT_SCHEMA",
    "SOLUTION",
    "TARGET",
    "THEOREM",
    "VERIFIER_ID",
    "Control",
    "ControlResult",
    "IsolatedReplayRunner",
    "LeanChecker",
    "LeanCode",
    "LeanEnvironment",
    "LeanFinding",
    "LeanIdentity",
    "LeanPin",
    "LeanSources",
    "NotReplayedError",
    "ReplayOutcome",
    "ReplayReceipt",
    "ReplayVerdict",
    "validate_environment",
    "verify_archive_replay",
]

RECEIPT_SCHEMA = "synth.econ.replay-receipt.v2"
VERIFIER_ID = "lean-kernel-check"
SOLUTION, TARGET, THEOREM = "Solution.lean", "Challenge.lean", "resolution"
_ENVIRONMENT_SCHEMA = "synth.econ.lean-environment.v1"
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./_-]{0,150}@sha256:[a-f0-9]{64}")


class ReplayVerdict(StrEnum):
    ACCEPTED = "accepted"
    # Lean checked the proof, and there was no approved target to compare it with.
    COMPILED_ONLY = "compiled_only"
    REJECTED = "rejected"
    NOT_REPLAYED = "not_replayed"


class ReplayOutcome(StrEnum):
    """What a verdict settles about the approved statement."""

    PROVED = "proved"
    REFUSED = "refused"
    UNKNOWN = "unknown"


_OUTCOMES: Mapping[ReplayVerdict, ReplayOutcome] = {
    ReplayVerdict.ACCEPTED: ReplayOutcome.PROVED,
    ReplayVerdict.REJECTED: ReplayOutcome.REFUSED,
    # Nobody approved the statement that was proved.
    ReplayVerdict.COMPILED_ONLY: ReplayOutcome.UNKNOWN,
    ReplayVerdict.NOT_REPLAYED: ReplayOutcome.UNKNOWN,
}


class LeanCode(StrEnum):
    """What one Lean check found, or why there was none."""

    CHECKED = "checked"
    COMPILE_FAILED = "compile_failed"
    KERNEL_REFUSED = "kernel_refused"
    UNAPPROVED_AXIOMS = "unapproved_axioms"
    UNFINISHED = "unfinished_proof"
    COMPILER_TRUST = "compiler_trust"
    STATEMENT_DIFFERS = "statement_differs"

    UNCONFIRMED = "unconfirmed"
    KERNEL_GAVE_UP = "kernel_gave_up"
    # Lean accepted the proof and an independent kernel did not, so neither verdict stands.
    SECOND_KERNEL_REFUSED = "second_kernel_refused"
    TARGET_MISSING = "target_missing"
    NO_DIAGNOSTIC = "lean_ended_without_diagnostic"
    LEAN_KILLED = "lean_killed"
    LEAN_DID_NOT_RUN = "lean_did_not_run"
    OUT_OF_MEMORY = "lean_out_of_memory"
    CHECKER_NOT_SHIPPED = "lean_checker_not_shipped"
    PLATFORM_UNSUPPORTED = "platform_unsupported"
    LEAN_NOT_CONFIGURED = "lean_not_configured"
    LEAN_INVALID = "lean_invalid"
    PROJECT_INVALID = "lean_project_invalid"
    PIN_UNREADABLE = "lean_pin_unreadable"
    RELEASE_MISMATCH = "lean_release_mismatch"
    LIBRARY_MISMATCH = "lean_library_mismatch"
    MATHLIB_MISMATCH = "mathlib_revision_mismatch"
    SOURCE_REFUSED = "source_refused"
    IMPORT_UNAVAILABLE = "import_unavailable"
    TARGET_UNREADABLE = "target_unreadable"
    LIMIT_REACHED = "limit_reached"
    CONTROL_FAILED = "control_failed"
    NO_PROOF = "no_lean_proof"


_REJECTED = frozenset(
    {
        LeanCode.COMPILE_FAILED,
        LeanCode.KERNEL_REFUSED,
        LeanCode.UNAPPROVED_AXIOMS,
        LeanCode.UNFINISHED,
        LeanCode.COMPILER_TRUST,
        LeanCode.STATEMENT_DIFFERS,
    }
)


class NotReplayedError(EconError):
    """Lean never judged the proof, so there is no verdict to record."""

    def __init__(self, code: LeanCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"Not replayed: {code}: {detail}")


@dataclass(frozen=True, slots=True)
class LeanEnvironment:
    """The build environment that a package's author declared."""

    image: str
    lean: str
    comparator: str


@dataclass(frozen=True, slots=True)
class LeanPin:
    """What the package fixes about Lean. An archive environment names no mathlib revision."""

    lean: str
    mathlib_revision: str | None


@dataclass(frozen=True, slots=True)
class LeanSources:
    """Files below ``lean/``. ``TARGET`` is absent when the package has no separate target."""

    files: Mapping[str, bytes]
    pin: LeanPin
    theorem: str = THEOREM


@dataclass(frozen=True, slots=True)
class LeanIdentity:
    """The Lean and compiled libraries that ran. ``None`` means no Lean project was used."""

    version: str
    commit: str
    project_manifest_sha256: str | None
    mathlib_revision: str | None


@dataclass(frozen=True, slots=True)
class LeanFinding:
    code: LeanCode
    detail: str = ""
    lean: LeanIdentity | None = None
    axioms: tuple[str, ...] = ()
    statement: str | None = None
    target_statement: str | None = None


class LeanChecker(Protocol):
    def check(self, sources: LeanSources, staging: Path) -> LeanFinding: ...


@dataclass(frozen=True, slots=True)
class Control:
    label: str
    solution: str
    expected: LeanCode


_CONTROL_TARGET = f"theorem {THEOREM} : True := by sorry\n"
CONTROLS = (
    Control("valid proof", f"theorem {THEOREM} : True := by trivial\n", LeanCode.CHECKED),
    Control("placeholder", f"theorem {THEOREM} : True := by sorry\n", LeanCode.UNAPPROVED_AXIOMS),
    Control(
        "different theorem", f"theorem {THEOREM} : 1 = 1 := by rfl\n", LeanCode.STATEMENT_DIFFERS
    ),
    Control(
        "missing lemma",
        f"theorem {THEOREM} : True := by exact no_such_lemma\n",
        LeanCode.COMPILE_FAILED,
    ),
)


@dataclass(frozen=True, slots=True)
class ControlResult:
    label: str
    expected: LeanCode
    found: LeanCode
    duration_ms: float

    @property
    def passed(self) -> bool:
        return self.found is self.expected


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class ReplayReceipt:
    verdict: ReplayVerdict
    finding: LeanFinding
    sources: LeanSources
    controls: tuple[ControlResult, ...]
    duration_ms: float
    declared_environment: LeanEnvironment | None = None
    archive_manifest_sha256: str | None = None
    verifier_id: str = VERIFIER_ID
    recorded_at: str = field(default_factory=_utc_now)

    @property
    def outcome(self) -> ReplayOutcome:
        return _OUTCOMES[self.verdict]

    @property
    def passed(self) -> bool:
        """The proof checks and proves the approved statement."""
        return self.outcome is ReplayOutcome.PROVED

    @property
    def compiled(self) -> bool:
        """The proof checks. What it proves may not have been compared with anything."""
        return self.verdict in (ReplayVerdict.ACCEPTED, ReplayVerdict.COMPILED_ONLY)

    def to_dict(self) -> dict[str, object]:
        finding = self.finding
        return {
            "schema": RECEIPT_SCHEMA,
            "verdict": str(self.verdict),
            "outcome": str(self.outcome),
            "code": str(finding.code),
            "detail": finding.detail,
            "theorem": self.sources.theorem,
            "statement": finding.statement,
            "target_statement": finding.target_statement,
            "axioms": list(finding.axioms),
            "lean": None if finding.lean is None else asdict(finding.lean),
            "pin": asdict(self.sources.pin),
            "declared_environment": None
            if self.declared_environment is None
            else asdict(self.declared_environment),
            "files_sha256": {
                name: digest(data) for name, data in sorted(self.sources.files.items())
            },
            "controls": [
                {
                    "check": item.label,
                    "expected": str(item.expected),
                    "found": str(item.found),
                    "passed": item.passed,
                    "duration_ms": round(item.duration_ms, 3),
                }
                for item in self.controls
            ],
            "duration_ms": round(self.duration_ms, 3),
            "verifier_id": self.verifier_id,
            "archive_manifest_sha256": self.archive_manifest_sha256,
            "recorded_at": self.recorded_at,
        }


def validate_environment(environment: object) -> LeanEnvironment:
    """Validate a pinned ``synth.econ.lean-environment.v1`` manifest."""
    if not isinstance(environment, dict) or set(environment) != {
        "schema",
        "image",
        "lean",
        "comparator",
    }:
        raise EconError("Invalid pinned Lean environment")
    image, lean, comparator = (environment[key] for key in ("image", "lean", "comparator"))
    if (
        environment["schema"] != _ENVIRONMENT_SCHEMA
        or not isinstance(image, str)
        or not _IMAGE.fullmatch(image)
        or not isinstance(lean, str)
        or not lean
        or not isinstance(comparator, str)
        or not comparator
    ):
        raise EconError("Invalid pinned Lean environment")
    return LeanEnvironment(image, lean, comparator)


def _verdict(finding: LeanFinding, sources: LeanSources) -> ReplayVerdict:
    if finding.code in _REJECTED:
        return ReplayVerdict.REJECTED
    if finding.code is not LeanCode.CHECKED:
        return ReplayVerdict.NOT_REPLAYED
    if TARGET not in sources.files:
        return ReplayVerdict.COMPILED_ONLY
    return ReplayVerdict.ACCEPTED


class IsolatedReplayRunner:
    """Runs the controls and then the package's own proof through one Lean checker."""

    def __init__(self, checker: LeanChecker) -> None:
        self._checker = checker

    def verify(
        self,
        sources: LeanSources,
        *,
        staging_parent: Path,
        declared_environment: LeanEnvironment | None = None,
        archive_manifest_sha256: str | None = None,
    ) -> ReplayReceipt:
        started = time.monotonic()
        with tempfile.TemporaryDirectory(dir=staging_parent, prefix=".replay-") as folder:
            controls, finding = self._run_controls(sources.pin, Path(folder))
            if finding is None:
                finding = self._checker.check(sources, Path(folder))
        return ReplayReceipt(
            verdict=_verdict(finding, sources),
            finding=finding,
            sources=sources,
            controls=controls,
            duration_ms=(time.monotonic() - started) * 1000.0,
            declared_environment=declared_environment,
            archive_manifest_sha256=archive_manifest_sha256,
        )

    def _run_controls(
        self, pin: LeanPin, staging: Path
    ) -> tuple[tuple[ControlResult, ...], LeanFinding | None]:
        """Results so far, and the finding that ends the replay when a control fails."""
        results: list[ControlResult] = []
        for control in CONTROLS:
            files = {TARGET: _CONTROL_TARGET.encode(), SOLUTION: control.solution.encode()}
            started = time.monotonic()
            found = self._checker.check(LeanSources(files, pin), staging)
            elapsed = (time.monotonic() - started) * 1000.0
            result = ControlResult(control.label, control.expected, found.code, elapsed)
            results.append(result)
            if result.passed:
                continue
            if found.code is not LeanCode.CHECKED and found.code not in _REJECTED:
                return tuple(results), found
            detail = (
                f"{control.label} control: expected {control.expected}, found {found.code}"
                f"\n{found.detail}"
            )
            return tuple(results), LeanFinding(LeanCode.CONTROL_FAILED, detail, found.lean)
        return tuple(results), None

    def verify_project(
        self, project: Project, *, expected: int, compile_only: bool = False
    ) -> ReplayReceipt:
        """Check a working project and record the verdict as a review, when there is one."""
        state = project.read()
        if state["revision"] != expected:
            raise EconError("Project revision changed before replay")
        if not compile_only and not (
            (approval := project.current(state, "statement")) and approval["verdict"] == "accepted"
        ):
            raise EconError("A current accepted statement review is required")
        artifacts = state["artifacts"]
        roles = {"model": "Model.lean", "solution": SOLUTION}
        if not compile_only:
            roles["target"] = TARGET
        if not {"environment", *roles} <= artifacts.keys():
            raise EconError("Replay requires an environment, model, challenge and solution")
        environment = validate_environment(
            json.loads(project.content(artifacts["environment"]["sha256"]))
        )
        files = {name: project.content(artifacts[role]["sha256"]) for role, name in roles.items()}
        receipt = self.verify(
            LeanSources(files, LeanPin(environment.lean, None)),
            staging_parent=project.root,
            declared_environment=environment,
        )
        if receipt.verdict is ReplayVerdict.NOT_REPLAYED:
            return receipt
        project.review(
            "compile" if compile_only else "replay",
            "accepted" if receipt.compiled else "rejected",
            receipt.verifier_id,
            Role.EXECUTOR,
            f"{receipt.verdict}: {receipt.finding.code}",
            isolated=compile_only,
            expected=expected,
            evidence=encode(receipt.to_dict()),
        )
        return receipt

    def verify_archive(self, archive_dir: Path, *, manifest_sha256: str) -> ReplayReceipt:
        """Replay an exported public archive without touching any working project."""
        if not SHA.fullmatch(manifest_sha256):
            raise EconError("Expected a 64-char hex --manifest-sha256 digest")
        checked = _verify_archive(archive_dir)
        if checked["manifest_sha256"] != manifest_sha256:
            raise EconError(
                f"Archive manifest SHA-256 mismatch: expected {manifest_sha256}, "
                f"got {checked['manifest_sha256']}"
            )
        lean = archive_dir.resolve(strict=True) / "lean"
        environment = validate_environment(json.loads((lean / "environment.json").read_bytes()))
        files = {name: (lean / name).read_bytes() for name in ("Model.lean", TARGET, SOLUTION)}
        with tempfile.TemporaryDirectory(prefix="synth-econ-archive-replay-") as scratch:
            return self.verify(
                LeanSources(files, LeanPin(environment.lean, None)),
                staging_parent=Path(scratch),
                declared_environment=environment,
                archive_manifest_sha256=manifest_sha256,
            )


def verify_archive_replay(
    archive_dir: Path, *, manifest_sha256: str, runner: IsolatedReplayRunner
) -> ReplayReceipt:
    return runner.verify_archive(archive_dir, manifest_sha256=manifest_sha256)
