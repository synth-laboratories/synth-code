"""Terminal rows for typed tool receipts and bounded previews."""

from __future__ import annotations

import re
from unicodedata import category

from rich.segment import Segment
from rich.style import Style

from .cells import cell_width
from .labels import code_label, plain_refusal
from .limits import LIMITS
from .row_provenance import LineSource, SourcedText, source_of
from .tool_call_paths import GUIDE_SUBJECT
from .transcript_wrap import wrap_sourced
from .view import fit_cells, sanitize_text

__all__ = ["tool_rows", "width_cells"]

TOOL_PREVIEW_ROWS = LIMITS.tool_preview_rows


# A target that is a bare tool code (`command_run`, `read_file`), not a command or path.
_TOOL_CODE = re.compile(r"[a-z]+(?:_[a-z]+)+")

# An extension read's target: `invoice-reconcile · read · invoices.csv`.
_EXTENSION_READ = re.compile(r"(?:^| · )read · ")

_REDUNDANT_RECEIPTS = frozenset({"Workspace call completed", "Owner declined workspace change"})


def _trim_redundant_preview(state: str, preview, omitted_lines: int):
    """Drop boilerplate-only receipts; the header already says Completed or Denied."""
    if state not in {"completed", "declined"} or omitted_lines:
        return preview
    non_empty = [line.strip() for line in preview if line.strip()]
    if non_empty and all(line in _REDUNDANT_RECEIPTS for line in non_empty):
        return ()
    return preview


# Runtime e7e08ce56 gives every stepped call a tool row; a settled agent tool reads as what it did
# (`• Set up check`, `• Summarized · weekly-import.csv`), never its name (`monitor_create`).
AGENT_TOOL_LABELS: dict[str, str] = {
    "panel_update": "Updated view", "open_side_agent_panel": "Opened panel", "ui_manage": "Arranged views",
    # The view tool settles as `ui` (qvb19: `Completed ui`).
    "ui": "Arranged views",
    "hide_monitor": "Hid check", "queue_to": "Queued message", "notify_user": "Notified you",
    "set_workflow_status": "Set workflow status", "read_journal": "Read journal",
    "group_activity": "Grouped activity", "ungroup_activity": "Ungrouped activity",
    "tool_registry_propose": "Proposed tool",
    "monitor_create": "Set up check", "monitor_update": "Updated check", "monitor_delete": "Removed check",
    "monitor_list": "Listed checks", "monitor_test": "Tested check", "monitor_templates": "Listed check templates",
    "playbook_append_lesson": "Recorded lesson", "playbook_promote": "Promoted playbook",
    "playbook_revise": "Revised playbook", "playbook_rollback": "Rolled back playbook",
    "playbook_strike": "Struck lesson",
    "research_record_append": "Recorded finding", "research_record_withdraw": "Withdrew finding",
    "research_record_query": "Searched findings", "research_record_summary": "Summarized findings",
    "research_record_verify_citations": "Checked citations",
    "memory_read": "Read memory", "hillclimb_read": "Read Hillclimb results",
    "hillclimb_evidence": "Read Hillclimb evidence", "glyph_summarize": "Summarized",
}


# A view call reads as what its action did (qya19 04B: a read-only `ui observe` read `Arranged views`);
# a layout change, or an action this client does not know, stays `Arranged views`.
_VIEW_ACTION_LABELS = {
    "observe": "Read views",
    "group_activity": "Grouped activity", "group_tools": "Grouped activity",
    "ungroup_activity": "Ungrouped activity",
}


def _agent_label(name: str, subject: object, preview) -> str:
    if name not in ("ui", "ui_manage"):
        return AGENT_TOOL_LABELS[name]
    # A refused view change: only when the finished preview carries the refusal.
    if any(isinstance(line, str) and plain_refusal(line) != line for line in preview):
        return "View change refused"
    return _VIEW_ACTION_LABELS.get(subject, AGENT_TOOL_LABELS[name]) if isinstance(subject, str) else AGENT_TOOL_LABELS[name]


# A subject that is a journal number or a raw id (`fact 30`, `queue-fd7db5ca…`, qua7/qvb19) names
# nothing the owner knows; the row drops it rather than print it.
_RAW_SUBJECT = re.compile(r"(?:fact|seq|event) \d+|(?:[a-z]+-)?[0-9a-f]{8,}…?|\d+")


def tool_rows(tool, width, sequence, files=()):
    state = tool["state"]
    verb = {
        "running": "Running",
        "incomplete": "Incomplete",
        "completed": "Ran" if tool["exit_code"] is not None else "Completed",
        "failed": "Failed",
        # One word for the owner's no across card, transcript and footer (qfv31): Denied.
        "declined": "Denied",
        # The runtime superseded the call's proposal: a newer one replaced it; nobody denied it.
        # `Replaced` read as "the file was replaced" beside a reply saying nothing applied (qvb31).
        "replaced": "Superseded",
        # The owner revoked the extension's access before its approved read ran (qha43).
        "revoked": "Revoked",
        "cancelled": "Cancelled",
    }.get(state, "?")
    details = []
    if tool["exit_code"] not in (None, 0):
        details.append(f"exit {tool['exit_code']}")
    if tool["duration_ms"] is not None:
        duration = tool["duration_ms"]
        details.append(f"{duration} ms" if duration < 1000 else f"{duration / 1000:.1f}s")
    target = tool["target"]
    if target == "synth_agents/delegate_subagents":
        target = "subagents"
        if state == "running":
            verb = "Launching"
        elif state == "completed":
            verb = "Queued"
    delegated = target == "delegate_subagents" and state in ("running", "completed")
    if delegated:
        # qsa23 05B: `• Delegated · sales-check`, named by the subagents the call opened.
        verb = "Delegating ·" if state == "running" else "Delegated ·"
        target = tool.get("subject") or "subagents"
    name, _, named = target.partition(" ")
    labeled = not delegated and name in AGENT_TOOL_LABELS
    if labeled:
        # `glyph_summarize east.csv` carries its subject after the name (tool_rows.rs).
        if _RAW_SUBJECT.fullmatch(named):
            named = ""
        if state == "completed":
            verb, target = _agent_label(name, tool.get("subject"), tool["preview"]), named
        else:
            target = code_label(name) + (f" · {named}" if named else "")
    if target in ("hillclimb_launch", "glyph_mount", "enable_pack"):
        target = (
            "Hillclimb launch"
            if target == "hillclimb_launch"
            else "Glyph panel"
            if target == "glyph_mount"
            else "Enable pack"
        )
        if state == "running":
            # The step stays open during owner approval. The tool start cannot prove dispatch.
            verb = "Requested"
    subject = tool.get("subject")
    if subject == GUIDE_SUBJECT and not delegated and not labeled and not _TOOL_CODE.fullmatch(target):
        # `• Read guide · research-core` (qya23 05B): the row target is the guide's own name.
        verb, target = ("Reading guide ·" if state == "running" else
                        "Read guide ·" if state == "completed" else f"{verb} Read guide ·"), target
    elif not delegated and _TOOL_CODE.fullmatch(target):
        target = code_label(target)
        if isinstance(subject, str) and subject:
            # `• Completed Read file · audit.csv` (qfu27 D6): four reads looked identical.
            room = width - width_cells(f"• {verb} {target} · ") - sum(width_cells(f" · {d}") for d in details)
            details.insert(0, _middle_ellipsis(subject, max(LIMITS.tool_row_subject_cells_min, room)))
    if labeled and not target and " " not in verb:
        target = "source"  # `• Summarized source`: a summary with no named source
    elif labeled and not target:
        verb, target = verb.rsplit(" ", 1)[0], verb.rsplit(" ", 1)[-1]  # `• Set up check`, no empty target
    elif labeled and state == "completed":
        verb += " ·"
    prefix = f"• {verb} "
    suffix = " · " + " · ".join(details) if details else ""
    prefix = _fit_ellipsis(prefix, width)
    available = width - width_cells(prefix)
    # Keep the details when they fit, while leaving a cell for the target.
    target = _fit_ellipsis(target, min(available, max(1, available - width_cells(suffix))))
    suffix = _fit_ellipsis(suffix, width - width_cells(prefix) - width_cells(target))
    rows = [
        (
            "error" if state == "failed" else "tool",
            (
                Segment(prefix, Style(bold=True)),
                Segment(target, Style(meta={"code": True})),
                Segment(suffix),
            ),
        )
    ]
    preview = _trim_redundant_preview(state, tool["preview"], tool["omitted_lines"])
    # A refusal reads in words, never its code (qha43: `Refused (plugin_grant_revoked)`).
    refused_verb = "Read" if _EXTENSION_READ.search(tool["target"]) else ""
    if tool["target"] == "temper_automation" and isinstance(subject, str) and subject:
        # `Validate preview refused · reason not reported`: the step the call asked for (qya39 09B).
        refused_verb = subject[:1].upper() + subject[1:]
    preview = tuple(plain_refusal(line, refused_verb) if isinstance(line, str) else line for line in preview)
    preview_prefix = fit_cells("  │ ", width)
    preview_room = width - width_cells(preview_prefix)
    # A failed tool's output is the diagnosis: it is expanded by default.
    shown = len(preview) if state == "failed" else TOOL_PREVIEW_ROWS
    # Continuation rows hang under the text, so a wrapped line reads (and copies) as one.
    continuation = " " * width_cells(preview_prefix)
    for line in preview[:shown]:
        # Long lines wrap onto continuation rows; a preview line is never cut.
        # Tabs expand as the receipt row expands them; a pane too narrow for text keeps the gutter.
        parts = wrap_sourced(sanitize_text(line), preview_room) if preview_room > 0 else ("",)
        for index, part in enumerate(parts):
            gutter = continuation if index else preview_prefix
            # The rail and the hanging indent paint, but only the preview text copies.
            source = source_of(part)
            rows.append(("muted", SourcedText(gutter + part, LineSource(
                line=source.line, text=source.text, continues=source.continues,
                gutter=width_cells(gutter),
            )) if isinstance(source, LineSource) else gutter + part))
    remaining = len(preview) - shown
    if remaining > 0:
        rows.append(
            ("muted", _fit_ellipsis(f"  · {remaining} more lines · /event {sequence}", width))
        )
    if omitted := tool["omitted_lines"]:
        rows.append(("muted", _fit_ellipsis(f"  · {omitted} output lines trimmed", width)))
    for path in files:
        rows.append(("muted", _fit_ellipsis(f"  └ {path}", width)))
    return rows


def _middle_ellipsis(path: str, width: int) -> str:
    """Shorten a path in the middle so its file name survives: `src/…/deep/audit.csv`."""
    if width_cells(path) <= width:
        return path
    tail = path.rsplit("/", 1)[-1]
    if width_cells(tail) + 2 > width:
        return _fit_ellipsis(tail, width)
    head_room = width - width_cells(tail) - 1
    return fit_cells(path, head_room) + "…" + tail if head_room > 0 else "…" + tail


def width_cells(text: str) -> int:
    if text.isascii() and text.isprintable():
        return len(text)
    return cell_width(text)


def _fit_ellipsis(text: str, width: int) -> str:
    """Fit text to `width` cells, marking a cut with an ellipsis."""
    if width <= 0:
        return ""
    # Controls that survive escape stripping (a lone ESC, BEL, NUL) paint as U+FFFD,
    # as `conversation._wrapped` does, so they never reach the terminal raw.
    cleaned = "".join(
        "\N{REPLACEMENT CHARACTER}" if category(char) == "Cc" else char
        for char in sanitize_text(text)
    )
    if width_cells(cleaned) <= width:
        return cleaned
    return fit_cells(cleaned, width - 1) + "…"
