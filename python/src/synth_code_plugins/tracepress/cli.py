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

from .analyzer import analyze_traces, compare_traces
from .contracts import (
    DEFAULT_LIMITS,
    AnalysisScope,
    OversizePolicy,
    StepRef,
    TracePressError,
)
from .glyph_view import build_glyph_payload, pack_state_payload, render_report_text
from .reader import open_step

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
    an.add_argument("--model", default=None, help="Optional model label (OpenRouter forbidden).")
    an.add_argument("--provider", default="synth-local-offline", help="Synth Code provider route.")
    an.add_argument("--prompt-version", default="v1", help="Prompt/spec version for cache keying.")
    an.add_argument("--cache-dir", default=None, help="Directory for content-addressed map cache.")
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
    report = analyze_traces(scope, cache_dir=cache_dir)
    if args.snapshot_out:
        _write_snapshot(Path(args.snapshot_out), pack_state_payload(report, limits=limits))
    if args.format == "text":
        stdout.write(render_report_text(report, glyph_active=not args.glyph_inactive))
    elif args.format == "glyph":
        _dump_json(stdout, build_glyph_payload(report, glyph_active=not args.glyph_inactive))
    else:
        _dump_json(stdout, report.to_dict())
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
            stdout.write(f"{mark} step={sref['step_index']} L{sref['line_number']}@{sref['byte_offset']} {row['preview']}\n")
    else:
        _dump_json(stdout, window.to_dict())
    return 0


def _run_compare(args: argparse.Namespace, stdout: TextIO) -> int:
    diff = compare_traces(args.failed, args.healthy, root_dir=Path(args.root))
    if args.format == "text":
        if not diff.diverged:
            stdout.write(f"No divergence: {diff.failed_path} vs {diff.healthy_path}\n")
        else:
            stdout.write(f"Diverged at step {diff.earliest_step_index}: {diff.reason}\n")
            if diff.failed_ref:
                stdout.write(f"  failed : {diff.failed_ref.uri()} · {diff.failed_summary}\n")
            if diff.healthy_ref:
                stdout.write(f"  healthy: {diff.healthy_ref.uri()} · {diff.healthy_summary}\n")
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
