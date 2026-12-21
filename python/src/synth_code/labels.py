"""One place that turns internal codes into words a user reads.

Known codes map to fixed labels; any other code is humanised (`snake_case` → `Snake case`),
so a raw identifier never reaches the screen. A `kind:detail` code reads `Kind · detail`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

# Refusal/state codes from `temper.projection.compute_controls` and Temper history
# dispositions. The Mac app keeps the same table (tests/test_v006_app_state_labels.py).
CODE_LABELS: Mapping[str, str] = MappingProxyType({
    "already_paused": "Already paused",
    "already_active": "Already active",
    "already_running": "Already running",
    "already_terminal": "Ended",
    "automation_failed": "Failed",
    "failed_requires_retry": "Failed",
    "limit_reached": "Limit reached",
    "stream_passive_subscription": "Passive stream",
    "paused_resume_first": "Paused",
    "no_active_execution": "Not running",
    "edit_locked": "Locked",
    "remove_protected": "Protected",
    "not_owner": "Not owner",
    "cleaned_up": "Cleaned up",
    "guard_false": "Guard not met",
    "no_match": "No match",
    "deduplicated": "Duplicate",
    "refused_inactive": "Inactive",
    "partially_failed": "Partly failed",
})
# Tool, action and source codes that cards, step rows and job controls show.
UI_CODE_LABELS: Mapping[str, str] = MappingProxyType({
    "install_local": "Local install",
    "command_run": "Run command",
    "read_file": "Read file",
    "create_file": "Create file",
    "replace_file": "Replace file",
    "edit_file": "Edit file",
    "plugin_disabled": "Plugin disabled",
    "mcp_call": "MCP write",
    "job_stop_read_only": "Job source is read-only",
    "job_identity_mismatch": "Job changed since it was shown",
})
FALLBACK_LABEL = "Unavailable"
# Refusal codes that reach the transcript (effect rows, tool receipts) as short words (qha43:
# `Refused (plugin_grant_revoked)` was on screen). The code itself stays in the details.
REFUSAL_WORDS: Mapping[str, str] = MappingProxyType({
    # The runtime's generic automation refusal; its cause is not journaled to clients (qya39 09B).
    "temper_automation_refused": "reason not reported",
    "plugin_grant_revoked": "access revoked",
    "plugin_access_revoked": "access revoked",
    "grant_revoked": "access revoked",
    "plugin_binding_changed": "extension changed",
    "plugin_disabled": "extension disabled",
    "plugin_unavailable": "extension unavailable",
    "plugin_backend_absent": "extension unavailable",
    "plugin_backend_unavailable": "extension unavailable",
    "plugin_host_unavailable": "extension unavailable",
    "plugin_host_timeout": "extension timed out",
    "plugin_host_failed": "extension failed",
    "plugin_host_input_failed": "extension failed",
    "plugin_host_reply_unavailable": "no reply",
    "plugin_host_reply_invalid": "invalid reply",
    "plugin_dispatch_refused": "invalid reply",
    "plugin_approval_invalid": "approval mismatch",
    "plugin_arguments_invalid": "invalid arguments",
    "plugin_arguments_out_of_scope": "outside approved scope",
    "plugin_request_too_large": "request too large",
    "plugin_workspace_invalid": "workspace changed",
    "plugin_requires_confined_host": "extension not confined",
    "digest_changed": "request changed",
    "digest_mismatch": "request changed",
    "stale": "request changed",
    "superseded": "replaced by a newer request",
    "scope_mismatch": "outside approval scope",
    "budget_exceeded": "spending limit reached",
    "expired": "approval expired",
    "policy_denied": "blocked by policy",
    "target_already_exists": "file already exists",
    "target_not_found": "file not found",
    "target_revision_conflict": "file changed since last read",
    "file_changed_outside_run": "file changed outside this run",
    "target_access_denied": "file access denied",
    "tool_not_granted": "tool not granted",
})
_REFUSED_PREVIEW = re.compile(r"(Refused|Research action refused) \(([a-z][a-z0-9_]*)\)")


_NAME_PART = re.compile(r"[^\s\-_./]+|[\s\-_./]+")
_NAME_SUFFIX = re.compile(r" · \d+$")


def fit_name(name: str, width: int) -> str:
    """NAME in WIDTH cells, cut only at a word or hyphen boundary, keeping the end that tells two
    names apart: `merchant-transactions-export · 2` → `merchant-…-export · 2` (qia27 06B read
    `merchant-transact…`). The middle goes first, then the start; a lone word ends with `…`."""
    from .cells import cell_width, fit_cells

    if cell_width(name) <= width:
        return name
    match = _NAME_SUFFIX.search(name)
    suffix = match.group(0) if match else ""
    stem = name[: len(name) - len(suffix)]
    parts = _NAME_PART.findall(stem)
    words = [index for index, part in enumerate(parts) if part.strip("-_./ ")]
    if len(words) >= 2:
        last = "".join(parts[words[-1]:])
        for keep in range(len(words) - 2, 0, -1):
            head = "".join(parts[: words[keep - 1] + 1])
            gap = parts[words[keep - 1] + 1] if words[keep - 1] + 1 < len(parts) else ""
            sep = gap if gap.strip() else " "
            candidate = f"{head}{sep}…{sep}{last}{suffix}"
            if cell_width(candidate) <= width:
                return candidate
        candidate = f"…{parts[words[-1] - 1] if words[-1] else ''}{last}{suffix}"
        if cell_width(candidate) <= width:
            return candidate
    room = width - 1 - cell_width(suffix)
    if room >= 1:
        return fit_cells(stem, room).rstrip(" -_./·") + "…" + suffix
    return fit_cells(name, max(width - 1, 0)) + "…" if width > 0 else ""


def refusal_words(code: str) -> str:
    """A refusal CODE as short lower-case words: the known words, else the code's words."""
    return REFUSAL_WORDS.get(code) or code_words(code) or "not applied"


def is_refusal(line: object, code: str) -> bool:
    """True for a `Refused (CODE)` preview line, with or without its ` · <path>`."""
    if not isinstance(line, str):
        return False
    match = _REFUSED_PREVIEW.fullmatch(line.strip().split(" · ", 1)[0])
    return match is not None and match.group(2) == code


def plain_refusal(line: str, verb: str = "") -> str:
    """`Refused (plugin_grant_revoked)` → `Read refused · access revoked` (VERB `Read`);
    any other line is returned unchanged."""
    refusal, sep, path = line.strip().partition(" · ")
    match = _REFUSED_PREVIEW.fullmatch(refusal)
    if match is None:
        return line
    head = match.group(1) if match.group(1) != "Refused" or not verb else f"{verb} refused"
    # The runtime adds the call's path: `Refused (plugin_grant_revoked) · invoices.csv`.
    return f"{head} · {refusal_words(match.group(2))}{sep}{path}"


def code_words(code: str) -> str:
    """CODE as lower-case words for use inside a line: `local_owner` → `local owner`."""
    return " ".join(code.replace("_", " ").replace("-", " ").split())


def code_label(code: str) -> str:
    """A short label for CODE: the known label, else its words in sentence case."""
    known = CODE_LABELS.get(code) or UI_CODE_LABELS.get(code)
    if known is not None:
        return known
    kind, sep, detail = code.partition(":")
    if sep and kind and detail:
        return f"{code_label(kind)} · {code_words(detail)}"
    words = code_words(code)
    return words[:1].upper() + words[1:] if words else FALLBACK_LABEL


def refused_control_line(action: str, name: str, reason: str) -> str:
    """One transcript/status line for a refused control: `Stop refused · <job> · <reason>`."""
    return f"{action} refused · {name} · {reason}"
