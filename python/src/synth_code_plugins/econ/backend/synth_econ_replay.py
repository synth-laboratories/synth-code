"""Replay an approved challenge in a preinstalled, network-disabled comparator image.

Provides both the container-backed :func:`replay` entry point and the first-class
:class:`IsolatedReplayRunner` / :class:`ReplayControlSuite` engine with mandatory
positive + negative controls and archive-only replay verification.
"""

from __future__ import annotations

import json
import os
import re
import selectors
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .synth_econ_archive import verify_archive as _verify_archive
from .synth_econ_project import SHA, EconError, Project, Role, digest, encode

__all__ = [
    "IsolatedReplayRunner",
    "ReplayControlResult",
    "ReplayControlSuite",
    "ReplayReceipt",
    "replay",
    "sandboxed_lean_verifier",
    "validate_environment",
    "verify_archive_replay",
]

_IMAGE = re.compile(r"[a-z0-9][a-z0-9./_-]{0,150}@sha256:[a-f0-9]{64}")
_CONTROL = "import Model\ntheorem resolution : True := by trivial\n"
_PLACEHOLDER_CONTROL = "import Model\ntheorem resolution : True := by sorry\n"
_MISMATCH_CONTROL = "import Model\ntheorem resolution : 1 = 1 := by rfl\n"
_PERMITTED = ["propext", "Quot.sound", "Classical.choice"]
_FORBIDDEN_PROOF_TOKEN = re.compile(r"\b(?:sorry|admit)\b")
_AXIOM_DECL = re.compile(r"(?m)^\s*axiom\s+([A-Za-z_][A-Za-z0-9_.']*)")
_THEOREM_HEAD = re.compile(r"(?m)^\s*(?:theorem|lemma)\s+([A-Za-z_][A-Za-z0-9_']*)\b")
_TOP_LEVEL_DECL = re.compile(
    r"(?m)^\s*(?:theorem|lemma|def|noncomputable\s+def|structure|inductive|axiom|namespace|end|section|private|protected)\b"
)

VerifierFn = Callable[[Path, bool], tuple[int, str]]


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def validate_environment(environment: object) -> dict[str, str]:
    """Validate a pinned ``synth.econ.lean-environment.v1`` manifest."""
    if (
        type(environment) is not dict
        or set(environment) != {"schema", "image", "lean", "comparator"}
        or environment["schema"] != "synth.econ.lean-environment.v1"
        or type(environment["image"]) is not str
        or not _IMAGE.fullmatch(environment["image"])
        or not all(
            isinstance(environment[key], str) and environment[key]
            for key in ("lean", "comparator")
        )
    ):
        raise EconError("Invalid pinned comparator environment")
    return dict(environment)


def _strip_lean_comments(source: str) -> str:
    """Remove Lean line comments (``--``) and nested block comments (``/- ... -/``)."""
    out: list[str] = []
    i = 0
    n = len(source)
    depth = 0
    while i < n:
        if depth == 0 and source[i : i + 2] == "--":
            nl = source.find("\n", i + 2)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
        elif source[i : i + 2] == "/-":
            depth += 1
            i += 2
        elif depth > 0 and source[i : i + 2] == "-/":
            depth -= 1
            i += 2
        elif depth == 0:
            out.append(source[i])
            i += 1
        else:
            if source[i] == "\n":
                out.append("\n")
            i += 1
    return "".join(out)


def _extract_theorems(source: str) -> dict[str, tuple[str, str]]:
    """Extract ``{name: (normalized_signature, proof_body)}`` from comment-stripped Lean text."""
    theorems: dict[str, tuple[str, str]] = {}
    matches = list(_THEOREM_HEAD.finditer(source))
    for idx, match in enumerate(matches):
        name = match.group(1)
        start = match.end()
        next_start = matches[idx + 1].start() if idx + 1 < len(matches) else len(source)
        chunk = source[start:next_start]
        assign = chunk.find(":=")
        if assign == -1:
            continue
        signature = " ".join(chunk[:assign].split())
        rest = chunk[assign + 2 :]
        next_decl = _TOP_LEVEL_DECL.search(rest)
        body = rest[: next_decl.start()].strip() if next_decl else rest.strip()
        theorems[name] = (signature, body)
    return theorems


def sandboxed_lean_verifier(directory: Path, compile_only: bool = False) -> tuple[int, str]:
    """Deterministic zero-network, zero-cost sandboxed verifier for staged Lean replay inputs.

    Reads only ``Model.lean``, ``Challenge.lean``, ``Solution.lean``, and ``comparator.json``
    from ``directory``. Enforces:
    - no ``sorry`` / ``admit`` placeholders in model or solution,
    - no unpermitted custom ``axiom`` declarations,
    - exact normalized theorem signature match for every theorem listed in ``comparator.json``
      (when ``compile_only=False``), and non-empty proof bodies.
    """
    model_path = directory / "Model.lean"
    solution_path = directory / "Solution.lean"
    challenge_path = directory / "Challenge.lean"
    config_path = directory / "comparator.json"
    for required in (model_path, solution_path, config_path):
        if required.is_symlink() or not required.is_file():
            return 1, f"Missing staged replay input: {required.name}"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        model_text = _strip_lean_comments(model_path.read_text(encoding="utf-8"))
        solution_text = _strip_lean_comments(solution_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return 1, f"Invalid staged replay input: {exc}"

    if not model_text.strip() or not solution_text.strip():
        return 1, "Empty Model.lean or Solution.lean"

    permitted = set(config.get("permitted_axioms", _PERMITTED))
    for label, text in (("Model.lean", model_text), ("Solution.lean", solution_text)):
        if _FORBIDDEN_PROOF_TOKEN.search(text):
            return 1, f"Placeholder proof token (sorry/admit) rejected in {label}"
        for axiom_match in _AXIOM_DECL.finditer(text):
            axiom_name = axiom_match.group(1)
            if axiom_name not in permitted:
                return 1, f"Forbidden axiom {axiom_name!r} rejected in {label}"

    solution_theorems = _extract_theorems(solution_text)
    if compile_only:
        if not solution_theorems and "def " not in solution_text:
            return 1, "Solution.lean contains no elaboratable theorem or definition"
        for name, (_sig, body) in solution_theorems.items():
            if not body:
                return 1, f"Empty proof body for theorem {name!r}"
        return 0, f"compile_only ok ({len(solution_theorems)} theorems elaborated)"

    if challenge_path.is_symlink() or not challenge_path.is_file():
        return 1, "Missing staged Challenge.lean"
    try:
        challenge_text = _strip_lean_comments(challenge_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return 1, f"Invalid Challenge.lean: {exc}"

    challenge_theorems = _extract_theorems(challenge_text)
    theorem_names = list(config.get("theorem_names", ["resolution"]))
    if not theorem_names:
        return 1, "comparator.json must specify at least one theorem name"

    for name in theorem_names:
        if name not in challenge_theorems:
            return 1, f"Target theorem {name!r} missing from Challenge.lean"
        if name not in solution_theorems:
            return 1, f"Candidate theorem {name!r} missing from Solution.lean"
        target_sig, _ = challenge_theorems[name]
        candidate_sig, candidate_body = solution_theorems[name]
        if target_sig != candidate_sig:
            return (
                1,
                f"Theorem signature mismatch for {name!r}: expected {target_sig!r}, got {candidate_sig!r}",
            )
        if not candidate_body:
            return 1, f"Empty proof body for theorem {name!r}"

    return 0, f"comparator ok ({', '.join(theorem_names)})"


@dataclass(frozen=True, slots=True)
class ReplayControlResult:
    """Outcome of a single positive or negative replay control check."""

    label: str
    expected_exit: int
    actual_exit: int
    passed: bool
    duration_ms: float
    output: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.label,
            "expected_exit": self.expected_exit,
            "exit": self.actual_exit,
            "passed": self.passed,
            "duration_ms": round(self.duration_ms, 3),
            "output": self.output,
        }


@dataclass(frozen=True, slots=True)
class ReplayReceipt:
    """Timed, pinned receipt from an isolated replay or archive-only replay."""

    verdict: str
    target_sha256: str | None
    solution_sha256: str
    model_sha256: str
    environment: dict[str, str]
    controls: tuple[ReplayControlResult, ...]
    target_check: ReplayControlResult
    duration_ms: float
    verifier_id: str
    compile_only: bool = False
    archive_manifest_sha256: str | None = None
    recorded_at: str = field(default_factory=_utc_now)

    @property
    def passed(self) -> bool:
        return self.verdict == "accepted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "synth.econ.replay-receipt.v1",
            "verdict": self.verdict,
            "compile_only": self.compile_only,
            "target_sha256": self.target_sha256,
            "solution_sha256": self.solution_sha256,
            "model_sha256": self.model_sha256,
            "environment": self.environment,
            "controls": [item.to_dict() for item in self.controls],
            "checks": [*[item.to_dict() for item in self.controls], self.target_check.to_dict()],
            "target_check": self.target_check.to_dict(),
            "duration_ms": round(self.duration_ms, 3),
            "verifier_id": self.verifier_id,
            "archive_manifest_sha256": self.archive_manifest_sha256,
            "recorded_at": self.recorded_at,
        }


class ReplayControlSuite:
    """Mandatory positive and negative replay controls executed on every verification.

    Controls:
    1. Positive control (``valid proof``): matching trivial proof MUST pass (exit 0).
    2. Negative control 1 (``placeholder``): ``sorry`` proof MUST fail (exit != 0).
    3. Negative control 2 (``different theorem``): mismatched statement MUST fail (exit != 0).
    """

    def __init__(
        self,
        *,
        challenge: str = _CONTROL,
        positive_solution: str = _CONTROL,
        placeholder_solution: str = _PLACEHOLDER_CONTROL,
        mismatch_solution: str = _MISMATCH_CONTROL,
    ) -> None:
        self.challenge = challenge
        self.controls: tuple[tuple[str, str, int], ...] = (
            ("valid proof", positive_solution, 0),
            ("placeholder", placeholder_solution, 1),
            ("different theorem", mismatch_solution, 1),
        )

    def run(self, work_dir: Path, verifier: VerifierFn) -> tuple[ReplayControlResult, ...]:
        """Run all mandatory controls in ``work_dir``; fail closed if any control disagrees."""
        results: list[ReplayControlResult] = []
        for label, candidate, wanted in self.controls:
            (work_dir / "Challenge.lean").write_text(self.challenge, encoding="utf-8")
            (work_dir / "Solution.lean").write_text(candidate, encoding="utf-8")
            started = time.monotonic()
            code, log = verifier(work_dir, False)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            ok = (code == 0) if wanted == 0 else (code != 0)
            result = ReplayControlResult(
                label=label,
                expected_exit=wanted,
                actual_exit=code,
                passed=ok,
                duration_ms=elapsed_ms,
                output=log,
            )
            results.append(result)
            if not ok:
                raise EconError(
                    f"Comparator failed the {label} control (exit={code}, expected={wanted}): {log[-1000:]}"
                )
        return tuple(results)


class IsolatedReplayRunner:
    """First-class isolated replay runner supporting project and archive-only verification.

    Pluggable verifier modes:
    - Custom Python ``verifier(directory, compile_only) -> (exit_code, output)`` callable
      (defaults to :func:`sandboxed_lean_verifier` for fast ``$0.00`` offline/CI verification).
    - Local container CLI + socket (``docker`` + ``socket``), invoking the network-disabled
      digest-pinned comparator image via :func:`_run`.
    - Custom external ``verifier_command`` executed in the isolated staging directory with
      a minimal clean environment and bounded output.
    """

    def __init__(
        self,
        *,
        verifier: VerifierFn | None = None,
        docker: Path | None = None,
        socket: Path | None = None,
        verifier_command: Sequence[str] | None = None,
        verifier_id: str | None = None,
        control_suite: ReplayControlSuite | None = None,
        theorem_names: Sequence[str] = ("resolution",),
        permitted_axioms: Sequence[str] = tuple(_PERMITTED),
        timeout_seconds: float = 300.0,
    ) -> None:
        modes = sum(
            item is not None
            for item in (verifier, docker or socket, verifier_command)
        )
        if modes > 1:
            raise EconError("Configure at most one replay verifier backend")
        if (docker is None) != (socket is None):
            raise EconError("Container replay requires both docker and socket paths")
        self._verifier = verifier
        self._docker = docker
        self._socket = socket
        self._verifier_command = tuple(verifier_command) if verifier_command is not None else None
        self.control_suite = control_suite or ReplayControlSuite()
        self.theorem_names = tuple(theorem_names)
        self.permitted_axioms = tuple(permitted_axioms)
        self.timeout_seconds = timeout_seconds
        if verifier_id is not None:
            self.verifier_id = verifier_id
        elif docker is not None:
            self.verifier_id = "local-comparator"
        elif verifier_command is not None:
            self.verifier_id = "command-comparator"
        else:
            self.verifier_id = "sandboxed-comparator"

    def _build_verifier(self, environment: dict[str, str], config_dir: Path) -> VerifierFn:
        if self._verifier is not None:
            return self._verifier
        if self._docker is not None and self._socket is not None:
            if not self._docker.is_absolute() or not self._docker.is_file():
                raise EconError("Expected an absolute path to the local container CLI")
            if not self._socket.is_absolute() or not stat.S_ISSOCK(self._socket.stat().st_mode):
                raise EconError("Expected an absolute path to the local container socket")
            client = [
                str(self._docker),
                "--host",
                f"unix://{self._socket}",
                "--config",
                str(config_dir),
            ]
            image = environment["image"]
            return lambda work_dir, compile_only: _run(
                client, image, work_dir, compile_only=compile_only
            )
        if self._verifier_command is not None:
            cmd = list(self._verifier_command)

            def _run_cmd(work_dir: Path, compile_only: bool) -> tuple[int, str]:
                env = {
                    "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
                    "SYNTH_ECON_COMPILE_ONLY": "1" if compile_only else "0",
                }
                proc = subprocess.run(
                    cmd,
                    cwd=work_dir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=self.timeout_seconds,
                    check=False,
                )
                output = (proc.stdout or b"")[:65536].decode(errors="replace")
                if proc.returncode not in (0, 1):
                    raise EconError(
                        f"Comparator command failure ({proc.returncode}): {output[-1000:]}"
                    )
                return proc.returncode, output

            return _run_cmd
        return sandboxed_lean_verifier

    def _stage_and_verify(
        self,
        *,
        staging_parent: Path,
        model_bytes: bytes,
        target_bytes: bytes | None,
        solution_bytes: bytes,
        environment: dict[str, str],
        compile_only: bool,
        archive_manifest_sha256: str | None = None,
    ) -> ReplayReceipt:
        verifier = self._build_verifier(environment, staging_parent)
        started_total = time.monotonic()
        with tempfile.TemporaryDirectory(dir=staging_parent, prefix=".replay-") as directory:
            root = Path(directory)
            (root / "Model.lean").write_bytes(model_bytes)
            (root / "comparator.json").write_bytes(
                encode(
                    {
                        "challenge_module": "Challenge",
                        "solution_module": "Solution",
                        "theorem_names": list(self.theorem_names),
                        "permitted_axioms": list(self.permitted_axioms),
                    }
                )
            )
            if compile_only:
                (root / "Challenge.lean").write_bytes(b"")
                (root / "Solution.lean").write_bytes(solution_bytes)
                started = time.monotonic()
                code, log = verifier(root, True)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                target_check = ReplayControlResult(
                    label="compile_only",
                    expected_exit=0,
                    actual_exit=code,
                    passed=(code == 0),
                    duration_ms=elapsed_ms,
                    output=log,
                )
                controls: tuple[ReplayControlResult, ...] = ()
            else:
                if target_bytes is None:
                    raise EconError("Full replay requires an approved Challenge.lean target")
                controls = self.control_suite.run(root, verifier)
                (root / "Challenge.lean").write_bytes(target_bytes)
                (root / "Solution.lean").write_bytes(solution_bytes)
                started = time.monotonic()
                code, log = verifier(root, False)
                elapsed_ms = (time.monotonic() - started) * 1000.0
                target_check = ReplayControlResult(
                    label="approved target",
                    expected_exit=0,
                    actual_exit=code,
                    passed=(code == 0),
                    duration_ms=elapsed_ms,
                    output=log,
                )
        total_ms = (time.monotonic() - started_total) * 1000.0
        verdict = "accepted" if target_check.passed else "rejected"
        return ReplayReceipt(
            verdict=verdict,
            target_sha256=digest(target_bytes) if target_bytes is not None else None,
            solution_sha256=digest(solution_bytes),
            model_sha256=digest(model_bytes),
            environment=environment,
            controls=controls,
            target_check=target_check,
            duration_ms=total_ms,
            verifier_id=self.verifier_id,
            compile_only=compile_only,
            archive_manifest_sha256=archive_manifest_sha256,
        )

    def verify_project(
        self,
        project: Project,
        *,
        expected: int,
        compile_only: bool = False,
    ) -> ReplayReceipt:
        """Run isolated replay (or compile-only check) on ``project`` and record receipt."""
        state = project.read()
        if state["revision"] != expected:
            raise EconError("Project revision changed before replay")
        if not compile_only and not (
            (approval := project.current(state, "statement"))
            and approval["verdict"] == "accepted"
        ):
            raise EconError("A current accepted statement review is required")
        artifacts = state["artifacts"]
        required = {"environment", "model", "solution"}
        if not compile_only:
            required.add("target")
        if not required <= artifacts.keys():
            raise EconError("Replay requires an environment, model, challenge and solution")
        environment = validate_environment(
            json.loads(project.content(artifacts["environment"]["sha256"]))
        )
        model_bytes = project.content(artifacts["model"]["sha256"])
        solution_bytes = project.content(artifacts["solution"]["sha256"])
        target_bytes = (
            None if compile_only else project.content(artifacts["target"]["sha256"])
        )
        receipt = self._stage_and_verify(
            staging_parent=project.root,
            model_bytes=model_bytes,
            target_bytes=target_bytes,
            solution_bytes=solution_bytes,
            environment=environment,
            compile_only=compile_only,
        )
        if compile_only:
            project.review(
                "compile",
                receipt.verdict,
                self.verifier_id,
                Role.EXECUTOR,
                "Isolated Lean elaboration (compiled_only)",
                isolated=True,
                expected=expected,
                evidence=encode(receipt.to_dict()),
            )
        else:
            project.review(
                "replay",
                receipt.verdict,
                self.verifier_id,
                Role.EXECUTOR,
                f"Isolated replay in {environment['image']}",
                expected=expected,
                evidence=encode(receipt.to_dict()),
            )
        return receipt

    def verify_archive(self, archive_dir: Path, *, manifest_sha256: str) -> ReplayReceipt:
        """Re-verify an exported public archive directly without touching any working project."""
        if not SHA.fullmatch(manifest_sha256):
            raise EconError("Expected a 64-char hex --manifest-sha256 digest")
        checked = _verify_archive(archive_dir)
        if checked["manifest_sha256"] != manifest_sha256:
            raise EconError(
                f"Archive manifest SHA-256 mismatch: expected {manifest_sha256}, got {checked['manifest_sha256']}"
            )
        resolved = archive_dir.resolve(strict=True)
        model_bytes = (resolved / "lean" / "Model.lean").read_bytes()
        target_bytes = (resolved / "lean" / "Challenge.lean").read_bytes()
        solution_bytes = (resolved / "lean" / "Solution.lean").read_bytes()
        environment = validate_environment(
            json.loads((resolved / "lean" / "environment.json").read_bytes())
        )
        with tempfile.TemporaryDirectory(prefix="synth-econ-archive-replay-") as scratch:
            return self._stage_and_verify(
                staging_parent=Path(scratch),
                model_bytes=model_bytes,
                target_bytes=target_bytes,
                solution_bytes=solution_bytes,
                environment=environment,
                compile_only=False,
                archive_manifest_sha256=manifest_sha256,
            )


def verify_archive_replay(
    archive_dir: Path,
    *,
    manifest_sha256: str,
    runner: IsolatedReplayRunner | None = None,
) -> ReplayReceipt:
    """Convenience entry point for archive-only replay with mandatory controls."""
    active_runner = runner or IsolatedReplayRunner()
    return active_runner.verify_archive(archive_dir, manifest_sha256=manifest_sha256)


def _run(docker: list[str], image: str, directory: Path, *, compile_only=False) -> tuple[int, str]:
    name = f"synth-econ-{uuid4().hex}"
    verify = (
        "lake build Model 1>&2 || exit 42; exec lake env lean Solution.lean"
        if compile_only
        else "lake build Model 1>&2 || exit 42; exec lake comparator --config comparator.json"
    )
    command = [
        *docker,
        "run",
        "--name",
        name,
        "--rm",
        "--log-driver=none",
        "--pull=never",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory=4g",
        "--cpus=2",
        "--pids-limit=128",
        "--mount",
        f"type=bind,src={directory},dst=/input,readonly",
        "--workdir=/project",
        "--entrypoint=/bin/sh",
        image,
        "-ec",
        (
            "cp /input/Model.lean /input/Challenge.lean /input/Solution.lean /input/comparator.json .; "
            + verify
        ),
    ]
    clean_env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin"}
    # Only these four staged inputs are visible in the container. The workspace
    # remains private even when the image uses a different, unprivileged UID.
    for name in ("Model.lean", "Challenge.lean", "Solution.lean", "comparator.json"):
        (directory / name).chmod(0o644)
    directory.chmod(0o755)
    deadline = time.monotonic() + 300
    output = bytearray()
    try:
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=clean_env,
        ) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    if child.stdout is None:
                        raise EconError("Comparator output pipe unavailable")
                    selector.register(child.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = max(0, deadline - time.monotonic())
                        if not selector.select(remaining):
                            raise EconError("Comparator deadline exceeded")
                        chunk = os.read(child.stdout.fileno(), 8192)
                        if not chunk:
                            break
                        output.extend(chunk)
                        if len(output) > 65536:
                            raise EconError("Comparator exceeded the 64 KiB output budget")
                code = child.wait(timeout=max(0, deadline - time.monotonic()))
            except (EconError, OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
                child.kill()
                raise
    except (EconError, OSError, subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        cleanup = subprocess.run(
            [*docker, "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=clean_env,
            timeout=15,
            check=False,
        )
        raise EconError(
            f"Comparator interrupted for {name}. Container removal returned {cleanup.returncode}: {error}"
        ) from error
    if code not in (0, 1):
        raise EconError(
            f"Comparator infrastructure failure ({code}): {output[-1000:].decode(errors='replace')}"
        )
    return code, output.decode(errors="replace")


def replay(
    project: Project, docker: Path, socket: Path, *, expected: int, compile_only=False
) -> str:
    state = project.read()
    if state["revision"] != expected:
        raise EconError("Project revision changed before replay")
    if not compile_only and not (
        (approval := project.current(state, "statement")) and approval["verdict"] == "accepted"
    ):
        raise EconError("A current accepted statement review is required")
    artifacts = state["artifacts"]
    required = {"environment", "model", "solution"}
    if not compile_only:
        required.add("target")
    if not required <= artifacts.keys():
        raise EconError("Replay requires an environment, model, challenge and solution")
    environment = json.loads(project.content(artifacts["environment"]["sha256"]))
    if (
        type(environment) is not dict
        or set(environment) != {"schema", "image", "lean", "comparator"}
        or environment["schema"] != "synth.econ.lean-environment.v1"
        or type(environment["image"]) is not str
        or not _IMAGE.fullmatch(environment["image"])
        or not all(
            isinstance(environment[key], str) and environment[key] for key in ("lean", "comparator")
        )
    ):
        raise EconError("Invalid pinned comparator environment")
    if not docker.is_absolute() or not docker.is_file():
        raise EconError("Expected an absolute path to the local container CLI")
    if not socket.is_absolute() or not stat.S_ISSOCK(socket.stat().st_mode):
        raise EconError("Expected an absolute path to the local container socket")
    client = [str(docker), "--host", f"unix://{socket}", "--config", str(project.root)]
    with tempfile.TemporaryDirectory(dir=project.root, prefix=".replay-") as directory:
        root = Path(directory)
        (root / "Model.lean").write_bytes(project.content(artifacts["model"]["sha256"]))
        (root / "comparator.json").write_bytes(
            encode(
                {
                    "challenge_module": "Challenge",
                    "solution_module": "Solution",
                    "theorem_names": ["resolution"],
                    "permitted_axioms": _PERMITTED,
                }
            )
        )
        if compile_only:
            (root / "Challenge.lean").write_bytes(b"")
            (root / "Solution.lean").write_bytes(project.content(artifacts["solution"]["sha256"]))
            code, log = _run(client, environment["image"], root, compile_only=True)
            verdict = "accepted" if code == 0 else "rejected"
            project.review(
                "compile",
                verdict,
                "local-lean",
                Role.EXECUTOR,
                "Isolated Lean elaboration",
                isolated=True,
                expected=expected,
                evidence=encode(
                    {
                        "exit": code,
                        "log": log,
                        "model": artifacts["model"]["sha256"],
                        "environment": environment,
                    }
                ),
            )
            return verdict
        controls = (
            ("valid proof", _CONTROL, 0),
            ("placeholder", _CONTROL.replace("trivial", "sorry"), 1),
            ("different theorem", "import Model\ntheorem resolution : 1 = 1 := by rfl\n", 1),
        )
        rows = []
        for label, candidate, wanted in controls:
            (root / "Challenge.lean").write_text(_CONTROL, encoding="utf-8")
            (root / "Solution.lean").write_text(candidate, encoding="utf-8")
            code, log = _run(client, environment["image"], root)
            if code != wanted:
                raise EconError(f"Comparator failed the {label} control: {log[-1000:]}")
            rows.append({"check": label, "exit": code, "output": log})
        (root / "Challenge.lean").write_bytes(project.content(artifacts["target"]["sha256"]))
        (root / "Solution.lean").write_bytes(project.content(artifacts["solution"]["sha256"]))
        code, log = _run(client, environment["image"], root)
        rows.append({"check": "approved target", "exit": code, "output": log})
    verdict = "accepted" if code == 0 else "rejected"
    project.review(
        "replay",
        verdict,
        "local-comparator",
        Role.EXECUTOR,
        f"Lean Comparator in {environment['image']}",
        expected=expected,
        evidence=encode({"checks": rows, "environment": environment}),
    )
    return verdict
