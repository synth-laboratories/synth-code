"""Command-line entry point shared by scripts, agent tools, TUI feeds, and Rex."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from synth_code.terminal_output import print_text

from .analyzer import analyze_traces, compare_traces
from .contracts import (
    DEFAULT_LIMITS,
    AnalysisReport,
    AnalysisScope,
    Finding,
    OversizePolicy,
    StepRef,
    StepWindow,
    TracePressError,
    TracePressErrorCode,
)
from .glyph_view import build_glyph_payload, pack_state_payload, render_report_text
from .reader import open_step, read_trace_file
from .redact import clip_text, redact_text

__all__ = ("build_parser", "main")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m synth_code_plugins.tracepress",
        description="Diagnose failed agent runs from saved traces with verified step jump targets.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    an = sub.add_parser("analyze", help="Analyze saved trace files or run directories.")
    an.add_argument("targets", nargs="+", help="Trace files or directories inside --root.")
    an.add_argument("--root", required=True, help="Authoritative scope root directory.")
    an.add_argument("--model", default=None, help="Model to use for an explicitly authorized provider route.")
    an.add_argument("--provider", default="synth-local-offline", help="Synth Code provider route.")
    an.add_argument("--max-model-calls", type=int, help="Explicit cap for the hosted model pass.")
    an.add_argument("--prompt-version", default="v1", help="Prompt/spec version for cache keying.")
    an.add_argument("--cache-dir", default=None, help="Directory for content-addressed map cache.")
    an.add_argument("--open-finding", type=int, help="Open the cited step for this one-based finding number.")
    an.add_argument("--format", choices=("json", "text", "glyph"), default="json")
    an.add_argument("--glyph-inactive", action="store_true", help="Emit degraded plain-text payload.")
    an.add_argument("--stale-after-seconds", type=float, default=None)
    an.add_argument("--oversize-policy", choices=("refuse", "truncate"), default="refuse")
    an.add_argument("--max-file-bytes", type=int, default=DEFAULT_LIMITS.max_file_bytes)
    an.add_argument("--max-records", type=int, default=DEFAULT_LIMITS.max_records_per_file)
    an.add_argument("--fail-on-corrupt", action="store_true")
    an.add_argument("--fail-on-missing", action="store_true")
    an.add_argument("--snapshot-out", default=None, help="Optional path to write tracepress-state JSON.")

    op = sub.add_parser("open-step", help="Open a verified trace step with bounded context.")
    op.add_argument("--root", required=True, help="Authoritative scope root directory.")
    op.add_argument("--trace-path", required=True, help="Relative trace path inside --root.")
    op.add_argument("--step-index", required=True, type=int)
    op.add_argument("--line-number", required=True, type=int)
    op.add_argument("--byte-offset", required=True, type=int)
    op.add_argument("--event-id", default=None)
    op.add_argument("--context-window", type=int, default=2)
    op.add_argument("--no-redact", action="store_true")
    op.add_argument("--format", choices=("json", "text"), default="json")

    cp = sub.add_parser("compare", help="Find the earliest divergence between failed and healthy traces.")
    cp.add_argument("failed", help="Failed trace path inside --root.")
    cp.add_argument("healthy", help="Healthy control trace path inside --root.")
    cp.add_argument("--root", required=True, help="Authoritative scope root directory.")
    cp.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def _write_snapshot(destination: Path, payload: dict[str, object]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")
    if len(encoded) > DEFAULT_LIMITS.max_state_payload_bytes:
        raise TracePressError(
            TracePressErrorCode.FILE_TOO_LARGE, destination.name, "TracePress snapshot exceeds the source byte bound.",
        )
    parent = destination.parent.resolve(strict=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tp-snap-", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
        os.replace(tmp_path, parent / destination.name)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _dump_json(stream: TextIO, payload: object) -> None:
    stream.write(json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n")


def _open_verified_finding(
    finding: Finding, report: AnalysisReport, scope: AnalysisScope, *, context_window: int = 2,
) -> StepWindow:
    step_ref = finding.step_ref
    window = open_step(step_ref, root_dir=scope.root_dir, limits=scope.limits, context_window=context_window)
    source = next((row for row in report.coverage if row.path == step_ref.trace_path), None)
    if source is None or source.content_sha256 != window.source_sha256:
        raise TracePressError(
            TracePressErrorCode.STEP_NOT_FOUND, step_ref.uri(), "Trace bytes changed after analysis.",
        )
    return window


def _inspection_snapshot(
    report: AnalysisReport, scope: AnalysisScope, opened: StepWindow | None,
) -> dict[str, object]:
    snapshot = pack_state_payload(report, limits=scope.limits)
    report_rows = report.findings[:scope.limits.max_state_findings]
    if not report_rows:
        return snapshot
    rows = snapshot["findings"]
    coverage = {source.path: source.content_sha256 for source in report.coverage}
    graders: dict[str, dict[str, object]] = {}
    for finding, row in zip(report_rows, rows, strict=True):
        try:
            window = opened if opened is not None and opened.target_ref == finding.step_ref else (
                _open_verified_finding(finding, report, scope, context_window=0)
            )
        except TracePressError as error:
            row["inspection_fault"] = error.code.value
            continue
        record = window.target_record
        row["opened_step"] = {
            "event": clip_text(window.target_ref.event_id or "", 96),
            "kind": clip_text(record["kind"], 64),
            "step_index": window.target_ref.step_index,
            "output": clip_text(record["error"] or record["text"] or record["preview"], 320),
            "exit_code": record["exit_code"],
        }
        path = finding.grader_evidence_ref
        if path is None or coverage.get(path) is None:
            continue
        if path not in graders:
            try:
                grader = read_trace_file(scope.root_dir, path, limits=scope.limits)
                if (grader.content_sha256 != coverage[path] or grader.source_format != "harbor_result"
                        or len(grader.steps) != 1):
                    raise TracePressError(
                        TracePressErrorCode.STEP_NOT_FOUND, path, "Grader bytes changed after analysis.",
                    )
                observed, = grader.steps
                detail = redact_text(observed.error or "")[0]
                graders[path] = {
                    "path": clip_text(path, 192), "status": clip_text(observed.status or "", 32),
                    "output": clip_text(detail, 192), "native_grade": grader.native_grade,
                }
            except TracePressError:
                graders[path] = {}
        if graders[path]:
            row["opened_grader"] = graders[path]
    return snapshot


def _run_analyze(args: argparse.Namespace, stdout: TextIO) -> int:
    max_total = max(DEFAULT_LIMITS.max_total_bytes, args.max_file_bytes)
    limits = replace(
        DEFAULT_LIMITS,
        max_file_bytes=args.max_file_bytes,
        max_total_bytes=max_total,
        max_records_per_file=args.max_records,
        stale_after_seconds=args.stale_after_seconds,
    )
    scope = AnalysisScope(
        root_dir=Path(args.root),
        targets=tuple(Path(item) for item in args.targets),
        model=args.model,
        provider_route=args.provider,
        prompt_version=args.prompt_version,
        limits=limits,
        oversize_policy=OversizePolicy(args.oversize_policy),
        fail_on_corrupt=args.fail_on_corrupt,
        fail_on_missing=args.fail_on_missing,
    )
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    report = analyze_traces(scope, cache_dir=cache_dir, max_model_calls=args.max_model_calls)
    step_window = None
    if args.open_finding is not None:
        index = args.open_finding - 1
        if not 0 <= index < len(report.findings):
            raise TracePressError(
                TracePressErrorCode.STEP_NOT_FOUND, str(args.open_finding),
                "Finding number is outside this report.",
            )
        step_window = _open_verified_finding(report.findings[index], report, scope)
    if args.snapshot_out:
        _write_snapshot(Path(args.snapshot_out), _inspection_snapshot(report, scope, step_window))
    if args.format == "text":
        print_text(render_report_text(report, glyph_active=not args.glyph_inactive), end="", file=stdout)
        if step_window is not None:
            print_text(f"\nStep {step_window.target_ref.uri()}\n{step_window.target_record['preview']}", file=stdout)
    elif args.format == "glyph":
        _dump_json(stdout, build_glyph_payload(
            report, glyph_active=not args.glyph_inactive, step_window=step_window,
        ))
    else:
        payload = report.to_dict()
        if step_window is not None:
            payload["selected_step"] = step_window.to_dict()
        _dump_json(stdout, payload)
    return 0


def _run_open_step(args: argparse.Namespace, stdout: TextIO) -> int:
    ref = StepRef(
        trace_path=args.trace_path,
        run_id=None,
        trial_id=None,
        episode_id=None,
        step_index=args.step_index,
        event_id=args.event_id,
        line_number=args.line_number,
        byte_offset=args.byte_offset,
    )
    window = open_step(
        ref,
        root_dir=Path(args.root),
        context_window=args.context_window,
        redact=not args.no_redact,
    )
    if args.format == "text":
        rows = [*window.before, window.target_record, *window.after]
        for row in rows:
            sref = row["step_ref"]
            mark = "▸" if sref["step_index"] == window.target_ref.step_index else " "
            print_text(f"{mark} step={sref['step_index']} L{sref['line_number']}@{sref['byte_offset']} {row['preview']}", file=stdout)
    else:
        _dump_json(stdout, window.to_dict())
    return 0


def _run_compare(args: argparse.Namespace, stdout: TextIO) -> int:
    diff = compare_traces(args.failed, args.healthy, root_dir=Path(args.root))
    if args.format == "text":
        if not diff.diverged:
            print_text(f"No divergence: {diff.failed_path} vs {diff.healthy_path}", file=stdout)
        else:
            print_text(f"Diverged at step {diff.earliest_step_index}: {diff.reason}", file=stdout)
            if diff.failed_ref:
                print_text(f"  failed : {diff.failed_ref.uri()} · {diff.failed_summary}", file=stdout)
            if diff.healthy_ref:
                print_text(f"  healthy: {diff.healthy_ref.uri()} · {diff.healthy_summary}", file=stdout)
    else:
        _dump_json(stdout, diff.to_dict())
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Execute the TracePress CLI and return a POSIX exit code."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "analyze":
            return _run_analyze(args, out)
        if args.command == "open-step":
            return _run_open_step(args, out)
        return _run_compare(args, out)
    except TracePressError as exc:
        if getattr(args, "format", "json") in ("json", "glyph"):
            _dump_json(err, {"error": exc.to_dict()})
        else:
            err.write(f"error: {exc}\n")
        return 2
