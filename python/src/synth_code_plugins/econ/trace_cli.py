"""``synth-econ trace``: check, import, record and export research traces."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from synth_code.client import Client

from .backend.synth_econ_project import EconError, Project
from .backend.synth_econ_trace import (
    Coverage,
    EconTraceStore,
    ValidationReport,
    Visibility,
    import_atif_trajectory,
    sha256_bytes,
    validate_trace_bundle,
)
from .backend.synth_econ_trace_atif import write_trajectory
from .backend.synth_econ_trace_disclosure import compute_bundle_sha256
from .backend.synth_econ_trace_import import import_trial
from .backend.synth_econ_trace_lineage import (
    Downstream,
    FollowUp,
    FreshRetry,
    Inherited,
    Lineage,
    Resume,
    Root,
    RunKind,
)
from .backend.synth_econ_trace_recorder import RunIdentity, RunRecorder, ended_pass
from .journal_trace import JournalFollower, run_identity, trace_folder

__all__ = ["add_trace_parser", "run_trace"]

MAX_TEXT_BYTES = 16 * 1024 * 1024
Outcome = tuple[dict[str, object], int, str]


def _add_run(command: argparse.ArgumentParser) -> None:
    command.add_argument("--bundle", type=Path, required=True)
    command.add_argument("--problem", required=True)
    command.add_argument("--question-file", type=Path, required=True)
    command.add_argument("--run-id", required=True)
    command.add_argument("--stage", required=True)
    command.add_argument("--runner", default="harbor")
    _add_lineage(command)
    command.add_argument("--json", action="store_true")


def _add_lineage(command: argparse.ArgumentParser) -> None:
    command.add_argument("--kind", type=RunKind, choices=list(RunKind), default=RunKind.ROOT)
    command.add_argument("--parent-run", action="append", default=[])
    command.add_argument("--parent-artifact", action="append", default=[], help="SHA-256")
    command.add_argument("--parent-manifest", help="SHA-256 of the parent's manifest.json")
    command.add_argument("--directions", type=Path, help="Text added by a follow-up")


def add_trace_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    trace = sub.add_parser("trace", help="Check, import, record and export research traces")
    actions = trace.add_subparsers(dest="trace_action", required=True)

    validate = actions.add_parser("validate", help="Validate an econ-trace/1 bundle directory")
    validate.add_argument("--bundle", type=Path, required=True)
    validate.add_argument("--controller-journal", type=Path)
    validate.add_argument("--json", action="store_true")

    harbor = actions.add_parser("import-harbor", help="Import a recorded Harbor trial")
    harbor.add_argument("--trial-dir", type=Path, required=True)
    harbor.add_argument("--output", type=Path, required=True)
    harbor.add_argument("--problem")
    harbor.add_argument("--run-id")
    harbor.add_argument("--stage", default="discovery")
    harbor.add_argument("--require-complete", action="store_true")
    _add_lineage(harbor)
    harbor.add_argument("--json", action="store_true")

    record = actions.add_parser("record-pass", help="Record one finished codex-pass folder")
    _add_run(record)
    record.add_argument("--pass-dir", type=Path, required=True)

    finish = actions.add_parser("finish-run", help="Close a recorded run")
    _add_run(finish)
    finish.add_argument("--output-file", type=Path, action="append", default=[])
    finish.add_argument("--evidence-file", type=Path, action="append", default=[])

    follow = actions.add_parser("record-run", help="Record a Synth Code run from its journal")
    follow.add_argument("project", type=Path)
    follow.add_argument("--state", type=Path, required=True)
    follow.add_argument("--run", required=True)
    follow.add_argument("--json", action="store_true")

    export = actions.add_parser("export-atif", help="Export a bundle to canonical ATIF v2 JSON")
    export.add_argument("--bundle", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    export.add_argument("--run-id")
    export.add_argument("--json", action="store_true")

    atif = actions.add_parser("import-atif", help="Import an ATIF trajectory into a new bundle")
    atif.add_argument("--trajectory", type=Path, required=True)
    atif.add_argument("--output", type=Path, required=True)
    atif.add_argument("--problem", required=True)
    atif.add_argument("--question-file", type=Path, required=True)
    atif.add_argument("--run-id", required=True)
    atif.add_argument("--json", action="store_true")


def _text(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise EconError(f"Not a regular file: {path}")
    if path.stat().st_size > MAX_TEXT_BYTES:
        raise EconError(f"Over {MAX_TEXT_BYTES} bytes: {path}")
    return path.read_bytes()


def _lineage(args: argparse.Namespace) -> tuple[Lineage, bytes | None]:
    """Build the run's lineage. Options that do not fit its kind are refused."""
    kind, runs, artifacts = args.kind, args.parent_run, args.parent_artifact
    directions = _text(args.directions) if args.directions is not None else None
    if (directions is not None) != (kind is RunKind.FOLLOW_UP):
        raise EconError("--directions belongs to --kind follow-up, which needs it")
    if kind is RunKind.ROOT:
        if runs or artifacts or args.parent_manifest:
            raise EconError("--kind root has no parent")
        return Root(), None
    if kind is RunKind.RETRY:
        if len(runs) != 1 or artifacts:
            raise EconError("--kind retry needs one --parent-run and no --parent-artifact")
        return FreshRetry(runs[0], args.parent_manifest), None
    if len(runs) != len(artifacts) or not runs:
        raise EconError(f"--kind {kind} needs a --parent-artifact for each --parent-run")
    inherited = tuple(
        Inherited(run, artifact, args.parent_manifest)
        for run, artifact in zip(runs, artifacts, strict=True)
    )
    if kind is RunKind.DOWNSTREAM:
        return Downstream(inherited), None
    if len(inherited) != 1:
        raise EconError(f"--kind {kind} has one parent")
    if directions is not None:
        return FollowUp(inherited[0], sha256_bytes(directions)), directions
    return Resume(inherited[0]), None


def _recorder(args: argparse.Namespace) -> RunRecorder:
    lineage, directions = _lineage(args)
    identity = RunIdentity(
        problem=args.problem,
        question=_text(args.question_file),
        run_id=args.run_id,
        stage=args.stage,
        runner=args.runner,
        lineage=lineage,
        directions=directions,
    )
    return RunRecorder(args.bundle, identity)


def _summary(report: ValidationReport) -> dict[str, object]:
    return {
        "ok": report.ok,
        "version": report.version,
        "problem": report.problem,
        "coverage": report.coverage,
        "visibility": report.visibility,
        "manifest_sha256": report.manifest_sha256,
        "run_count": report.run_count,
        "call_count": report.call_count,
        "object_count": report.object_count,
        "gap_count": report.gap_count,
        "journal_checked": report.journal_checked,
    }


def _line(report: ValidationReport) -> str:
    return (
        f"problem={report.problem} runs={report.run_count} calls={report.call_count} "
        f"objects={report.object_count} coverage={report.coverage} gaps={report.gap_count}"
    )


def _validate(args: argparse.Namespace) -> Outcome:
    report = validate_trace_bundle(args.bundle, controller_journal=args.controller_journal)
    payload = _summary(report) | {"verified_digests": list(report.verified_digests)}
    return payload, 0, f"Trace bundle valid ({report.version}): {_line(report)}"


def _import_harbor(args: argparse.Namespace) -> Outcome:
    lineage, directions = _lineage(args)
    problem = args.problem.strip() if args.problem else None
    imported = import_trial(
        args.trial_dir,
        args.output,
        problem=problem or None,
        run_id=args.run_id,
        stage=args.stage,
        lineage=lineage,
        directions=directions,
        complete=args.require_complete,
    )
    payload = _summary(imported.report) | {
        "output": str(args.output),
        "run_id": imported.run.id,
        "stage": imported.run.stage,
        "kind": imported.run.kind,
        "bundle_sha256": compute_bundle_sha256(args.output),
    }
    return payload, 0, f"Imported {args.trial_dir.name} -> {args.output}\n{_line(imported.report)}"


def _record_pass(args: argparse.Namespace) -> Outcome:
    call = ended_pass(args.pass_dir)
    outcome = _recorder(args).record(call)
    payload = {"ok": True, "call_id": call.id, "status": call.status.value, "outcome": outcome.value}
    return payload, 0, f"{call.id}: {outcome}"


def _finish_run(args: argparse.Namespace) -> Outcome:
    digest = _recorder(args).finish(
        outputs=[_text(path) for path in args.output_file],
        evidence=[_text(path) for path in args.evidence_file],
    )
    report = validate_trace_bundle(args.bundle)
    return _summary(report), 0, f"Finished {args.run_id} ({digest[:12]}): {_line(report)}"


def _record_run(args: argparse.Namespace) -> Outcome:
    project = Project(args.project)
    recorder = RunRecorder(trace_folder(project, f"run-{args.run}"), run_identity(project, args.run))
    with Client(args.state, args.run) as client:
        new = JournalFollower(client, recorder).catch_up()
    payload = {"ok": True, "bundle": str(recorder.bundle), "new_calls": new}
    return payload, 0, f"Recorded {new} new calls in {recorder.bundle}"


def _export(args: argparse.Namespace) -> Outcome:
    written = write_trajectory(args.bundle, args.output, run_id=args.run_id)
    payload = {
        "ok": True,
        "bundle": str(args.bundle),
        "output": str(args.output),
        "schema_version": written.schema_version,
        "session_id": written.session_id,
        "step_count": written.steps,
        "branch_count": written.branches,
        "sha256": written.sha256,
    }
    text = f"Exported {written.schema_version} trajectory ({written.steps} steps) to {args.output}"
    return payload, 0, text


def _import_atif(args: argparse.Namespace) -> Outcome:
    if args.output.exists():
        raise EconError(f"Output already exists: {args.output}")
    store = EconTraceStore.create(
        args.output,
        problem=args.problem,
        question=_text(args.question_file),
        coverage=Coverage.COMPLETE.value,
        visibility=Visibility.PRIVATE.value,
    )
    try:
        import_atif_trajectory(args.trajectory, store, run_id=args.run_id, select_last_output=True)
        report = validate_trace_bundle(args.output)
    except BaseException:
        shutil.rmtree(args.output)
        raise
    return _summary(report), 0, f"Imported {args.trajectory.name}: {_line(report)}"


_ACTIONS = {
    "validate": _validate,
    "import-harbor": _import_harbor,
    "record-pass": _record_pass,
    "finish-run": _finish_run,
    "record-run": _record_run,
    "export-atif": _export,
    "import-atif": _import_atif,
}


def run_trace(args: argparse.Namespace) -> Outcome:
    return _ACTIONS[args.trace_action](args)
