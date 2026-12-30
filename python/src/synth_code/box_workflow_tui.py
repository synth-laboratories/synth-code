"""ANSI-safe plain-text TUI renderers for containerized proof workflows."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Final

from .agent_box import count, size
from .approval_marks import visible
from .box_workflow import (
    BoxWorkflowAgent,
    BoxWorkflowRun,
    BoxWorkflowState,
    StageState,
)
from .home_paths import home_relative

__all__ = (
    "STAGE_GLYPHS",
    "handle_workflows_subcommand",
    "render_detail",
    "render_list",
    "summary_pill",
)

STAGE_GLYPHS: Final = MappingProxyType(
    {
        StageState.DONE.value: "[✓]",
        StageState.ACTIVE.value: "[●]",
        StageState.PENDING.value: "[ ]",
        StageState.FAILED.value: "[✗]",
        StageState.STOPPED.value: "[■]",
    }
)

_OUTPUT_LINES_MAX: Final = 40
_DIFF_LINES_MAX: Final = 120
_FILES_LIST_MAX: Final = 32
_FILE_KINDS: Final = MappingProxyType({"added": "New", "changed": "Changed", "deleted": "Deleted"})


def _format_elapsed(elapsed_s: float | None) -> str:
    if elapsed_s is None:
        return "—"
    if elapsed_s < 60:
        return f"{elapsed_s:.1f}s"
    minutes, seconds = divmod(round(elapsed_s), 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m"


def _format_workspace(workspace: str) -> str:
    if not workspace:
        return "—"
    return visible(home_relative(Path(workspace)))


def _stage_progress(run: BoxWorkflowRun) -> str:
    done = sum(1 for stage in run.stages if stage.state == StageState.DONE.value)
    active = next(
        (
            stage.label
            for stage in run.stages
            if stage.state in {StageState.ACTIVE.value, StageState.FAILED.value, StageState.STOPPED.value}
        ),
        run.status_word,
    )
    return f"{done}/{len(run.stages)} {active}"


def _quoted_lines(text: str, max_lines: int) -> list[str]:
    """Prefix every untrusted box line with `│ ` so output can never spoof Synth Code cards."""
    raw_lines = text.splitlines()
    shown = raw_lines[:max_lines]
    quoted = [f"│ {visible(line)}" for line in shown]
    if len(raw_lines) > max_lines:
        quoted.append(f"│ … +{len(raw_lines) - max_lines} lines")
    return quoted


def summary_pill(runs: Sequence[BoxWorkflowRun]) -> str | None:
    """Compact status-bar/drawer summary pill, or `None` when no box workflows exist."""
    if not runs:
        return None
    total = len(runs)
    head = f"Box workflow {total}" if total == 1 else f"Box workflows {total}"
    running = [run for run in runs if run.state == BoxWorkflowState.WORKING.value]
    failed = [run for run in runs if run.state == BoxWorkflowState.FAILED.value]

    if running:
        featured = running[0]
        state_part = f"{len(running)} running"
    elif failed:
        featured = failed[0]
        state_part = f"{len(failed)} failed"
    else:
        featured = runs[0]
        state_part = featured.status_word.lower()

    model = visible(featured.model).strip()
    subject = f"{featured.agent} {model}".strip()
    return f"{head} · {state_part} · {subject}"


def render_list(runs: Sequence[BoxWorkflowRun]) -> str:
    """Crisp plain-text table of unique containerized workflow runs."""
    if not runs:
        return "Box workflows · none"

    headers = ("ID", "Agent", "Model", "State", "Stage", "Changes", "Image", "Elapsed")
    rows: list[tuple[str, ...]] = []
    for run in runs:
        rows.append(
            (
                visible(run.id),
                visible(run.agent),
                visible(run.model) or "—",
                run.status_word,
                _stage_progress(run),
                count(run.files_changed, "file"),
                visible(run.image_short) or "—",
                _format_elapsed(run.elapsed_s),
            )
        )

    widths = [max(len(headers[col]), *(len(row[col]) for row in rows)) for col in range(len(headers))]

    def _fmt(cells: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[idx]) for idx, cell in enumerate(cells)).rstrip()

    lines = [
        f"Box workflows ({len(runs)})",
        _fmt(headers),
        _fmt(["─" * w for w in widths]),
        *(_fmt(row) for row in rows),
    ]
    return "\n".join(lines)


def render_detail(run: BoxWorkflowRun, *, diff_text: str = "") -> str:
    """Full single-workflow card with stage pipeline, isolation badges, files, and quoted output."""
    agent_title = BoxWorkflowAgent(run.agent).display_name
    header_parts = [visible(run.id), agent_title]
    if run.model:
        header_parts.append(visible(run.model))
    header_parts.append(run.status_word)
    if run.elapsed_s is not None:
        header_parts.append(_format_elapsed(run.elapsed_s))

    pipeline = " → ".join(
        f"{STAGE_GLYPHS.get(stage.state, '[ ]')} {visible(stage.label)}" for stage in run.stages
    )
    sec = run.security
    isolation = (
        f"Isolation · network:{visible(sec.get('network', 'none'))}"
        f" · rootfs:{visible(sec.get('rootfs', 'read-only'))}"
        f" · keys:{visible(sec.get('key_mode', 'stand-in'))}"
        f" · search:{visible(sec.get('vendor_search', 'refused'))}"
    )

    lines = [
        " · ".join(header_parts),
        pipeline,
        f"Image · {visible(run.image_short) or '—'} · Workspace · {_format_workspace(run.workspace)}",
        isolation,
    ]

    if run.fault:
        lines.append(f"Fault · {visible(run.fault)}")

    if run.files or run.changed_paths or run.files_changed:
        lines.append(f"Changes · {count(run.files_changed, 'file')}")
        if run.files:
            for entry in run.files[:_FILES_LIST_MAX]:
                parts = [_FILE_KINDS.get(entry.kind, entry.kind), visible(entry.path)]
                if entry.bytes is not None and entry.kind != "deleted":
                    parts.append(size(entry.bytes))
                if entry.executable:
                    parts.append("exec")
                parts.append(visible(entry.why) if entry.why else entry.fit)
                lines.append("  " + " · ".join(parts))
            if len(run.files) > _FILES_LIST_MAX:
                lines.append(f"  … +{len(run.files) - _FILES_LIST_MAX} files")
        elif run.changed_paths:
            for path in run.changed_paths[:_FILES_LIST_MAX]:
                lines.append(f"  {visible(path)}")
            if len(run.changed_paths) > _FILES_LIST_MAX:
                lines.append(f"  … +{len(run.changed_paths) - _FILES_LIST_MAX} files")

    if run.said:
        lines.append("Output")
        lines.extend(_quoted_lines(run.said, _OUTPUT_LINES_MAX))

    if diff_text:
        lines.append("Diff")
        lines.extend(_quoted_lines(diff_text, _DIFF_LINES_MAX))

    return "\n".join(lines)


def _match_run(target: str, runs: Sequence[BoxWorkflowRun]) -> BoxWorkflowRun:
    exact = next((run for run in runs if run.id == target), None)
    if exact is not None:
        return exact
    matches = [run for run in runs if run.id.startswith(target)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"workflow_ambiguous: {visible(target[:64])}")
    raise ValueError(f"workflow_not_found: {visible(target[:64])}")


def handle_workflows_subcommand(
    rest: str,
    runs: Sequence[BoxWorkflowRun],
    *,
    fetch_diff: Callable[[BoxWorkflowRun], str] | None = None,
) -> str:
    """Handle `workflows`, `workflows <id>`, and `workflow <id>` subcommands cleanly."""
    tokens = rest.strip().split()
    if tokens and tokens[0] in {"workflows", "workflow"}:
        tokens = tokens[1:]
    if not tokens:
        return render_list(runs)
    if len(tokens) > 1:
        raise ValueError("invalid_arguments: expected [workflows|workflow] [ID]")
    run = _match_run(tokens[0], runs)
    diff_text = fetch_diff(run) if fetch_diff is not None else ""
    return render_detail(run, diff_text=diff_text)
