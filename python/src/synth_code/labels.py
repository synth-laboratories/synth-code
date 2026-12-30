"""One place that turns internal codes into words a user reads.

Known codes map to fixed labels; any other code is humanised (`snake_case` → `Snake case`),
so a raw identifier never reaches the screen. A `kind:detail` code reads `Kind · detail`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType

from .owner_refusal_words import OWNER_REFUSAL_WORDS
from .side_angel_words import SIDE_ANGEL_WORDS
from .tool_refusal_words import TOOL_REFUSAL_WORDS

# State and refusal codes both clients show. The Mac app keeps the same table
# (tests/test_v006_app_state_labels.py).
CODE_LABELS: Mapping[str, str] = MappingProxyType({
    "event_unreadable": "Event not readable",
    # Why nothing says how a command ended (`Doubt`, src/command_result.rs).
    "command_worker_lost": "Interrupted",
    "command_exit_unreadable": "Result not readable",
    "time_zone_directory_missing": "Time zone files missing",
    "time_zone_file_invalid": "File not complete",
    "time_zone_file_unreadable": "File not readable",
    "already_paused": "Already paused",
    "already_active": "Already active",
    "limit_reached": "Limit reached",
    "not_owner": "Not owner",
    "cleaned_up": "Cleaned up",
    "no_match": "No match",
    "deduplicated": "Duplicate",
    "partially_failed": "Partly failed",
    "alpha_sign_in_required": "Sign in required",
    "core_sign_in_required": "Sign in required",
    "model_closed": "This project's rule keeps its text from this model · /security",
    "model_access_required": "Allow this model for the project first",
    "alpha_policy_not_offered": "Access requests unavailable",
    "alpha_policy_unreachable": "Synth not reachable",
    "alpha_policy_refused": "Access request refused",
    "runtime_identity_mismatch": "Open in another version",
    "runtime_other_version_works": "Another version still works here",
    "runtime_other_version_approval": "Approval waits in another version",
    "runtime_other_version_automation": "Automation waits in another version",
    "runtime_journal_other_format": "Record of another version",
})
# Tool, action and source codes that cards, step rows and job controls show.
UI_CODE_LABELS: Mapping[str, str] = MappingProxyType({
    "install_local": "Local install",
    "command_run": "Run command",
    "read_file": "Read file",
    "box_command": "Run command in the box",
    "box_agent_status": "Boxed agent status",
    "box_agent_launch": "Launch boxed agent",
    "box_read": "Read file in the box",
    "box_write": "Write file in the box",
    "box_edit": "Edit file in the box",
    "box_search": "Search the box",
    "box_list": "List files of the box",
    "create_file": "Create file",
    "replace_file": "Replace file",
    "edit_file": "Edit file",
    "grade_record": "Record score",
    "plugin_disabled": "Plugin disabled",
    "mcp_call": "MCP write",
    "monitor_create": "Set up watcher",
    "plugin_read": "Extension read",
    "job_stop_read_only": "Job source is read-only",
    "job_identity_mismatch": "Job changed since it was shown",
    # What a tool call does, for a row that has not finished it (`Failed Arrange views`) and a card.
    "ui": "Arrange views",
    "ui_manage": "Arrange views",
    "panel_update": "Update view",
    "author_glyph_view": "Make view",
    "open_side_agent_panel": "Open panel",
    "glyph_summarize": "Summarize",
    "temper_automation": "Automation",
    "security_change": "Security",
    "outside_write": "Write to GitHub",
    "monitor_test": "Test check",
    "monitor_update": "Update check",
    "monitor_delete": "Remove check",
    "monitor_list": "List checks",
    "open_tools": "Open tools",
    "monitor_templates": "List check templates",
    "hide_monitor": "Hide check",
    "queue_to": "Queue message",
    "notify_user": "Notify you",
    "update_plan": "Update plan",
    "set_workflow_status": "Set workflow status",
    "group_activity": "Group activity",
    "ungroup_activity": "Ungroup activity",
    "read_journal": "Read journal",
    "compute_figures": "Compute figures",
    "mcp_search": "Search tools",
    "mcp_describe": "Read tool description",
    "mcp_run": "Run tool script",
    "agent_add": "Add agent",
    "agent_remove": "Remove agent",
    "agent_revise": "Change agent",
    "agent_rollback": "Restore agent",
    "memory_read": "Read memory",
    "hillclimb_read": "Read Hillclimb results",
    "hillclimb_evidence": "Read Hillclimb evidence",
    "research_record_append": "Record finding",
    "research_record_withdraw": "Withdraw finding",
    "research_record_query": "Search findings",
    "research_record_summary": "Summarize findings",
    "research_record_verify_citations": "Check citations",
    "playbook_append_lesson": "Record lesson",
    "playbook_promote": "Promote playbook",
    "playbook_revise": "Revise playbook",
    "playbook_rollback": "Roll back playbook",
    "playbook_strike": "Strike lesson",
    "tool_registry_propose": "Propose tool",
    "result_walkthrough_compile_and_file": "Write result walkthrough",
    "result_walkthrough_read": "Read result walkthrough",
    "run_bounded_comparison": "Compare runs",
    "workspace_evaluate": "Evaluate policy",
    "workspace_compare": "Compare policies",
    "script_launch": "Run script",
    "script_result": "Read script result",
    "command_result": "Read command result",
    "count_bytes": "Measure file",
    "credential_list": "List credentials",
    "advisor_ask_owner": "Ask you",
    "advance_review": "Continue after review",
    "resolve_handoff": "Answer message",
    "hillclimb_results": "Read Hillclimb results",
})
FALLBACK_LABEL = "Unavailable"
# Refusal codes that reach the transcript (effect rows, tool receipts) as short words (qha43:
# `Refused (plugin_grant_revoked)` was on screen). The code itself stays in the details.
REFUSAL_WORDS: Mapping[str, str] = MappingProxyType({
    **OWNER_REFUSAL_WORDS,
    **TOOL_REFUSAL_WORDS,
    "invalid_effort": "effort unavailable for this model",
    "invalid_token_limit": "token limit outside the allowed range",
    "codex_account_changed": "ChatGPT account changed since review",
    "invalid_agent_intent": "unsupported agent request",
    "invalid_keep_words": "invalid words to preserve",
    "offline_runtime_required": "runtime has not confirmed offline mode",
    # The runtime's generic automation refusal; its cause is not journaled to clients (qya39 09B).
    "temper_automation_refused": "reason not reported",
    "subagent_input_unsupported": "it is not running",
    "subagent_finished": "it had finished",
    "active_provider_turn_required": "it is not running",
    "invalid_steer": "too long",
    "steering_budget_exhausted": "no more messages in this turn",
    # An automation an agent described that cannot run as written.
    "automation_label_invalid": "name not valid",
    "automation_unreadable": "not readable · you can remove it",
    "automation_panel_owner_only": "only you can link a panel",
    "automation_check_invalid": "check not valid",
    "automation_check_source_unsupported": "source cannot be checked",
    "automation_schedule_invalid": "schedule not valid",
    "automation_time_zone_invalid": "time zone not valid",
    "automation_event_invalid": "event not valid",
    "automation_would_repeat_itself": "would start itself again",
    "automation_states_invalid": "states not valid",
    "automation_transitions_invalid": "transitions not valid",
    "automation_steps_invalid": "steps not valid",
    "automation_command_invalid": "command not valid",
    "automation_note_invalid": "note not valid",
    "automation_target_unknown": "target not found",
    "automation_already_exists": "name already used",
    "automation_id_invalid": "name not valid",
    "automation_arguments_invalid": "request not valid",
    "plugin_grant_revoked": "access revoked",
    "plugin_access_revoked": "access revoked",
    "denied_grant_revoked": "access revoked",
    "plugin_not_approved": "not approved yet",
    "grant_revoked": "access revoked",
    "plugin_binding_changed": "extension changed",
    "plugin_disabled": "extension disabled",
    "pack_offer_declined": "you declined it",
    "pack_offer_deferred": "you said later",
    "plugin_unavailable": "extension unavailable",
    "plugin_backend_absent": "program not in this install",
    "plugin_uv_missing": "cannot find uv",
    "plugin_not_bundled": "not in this build",
    "registration_absent": "not set up",
    "awaiting_environment": "not installed",
    "hosted_data_unavailable": "no data source in this build",
    "plugin_installing": "still being installed",
    "plugin_backend_unavailable": "program not set up",
    "plugin_host_unavailable": "plugin host not running",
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
    "plugin_not_found": "extension not found",
    "plugin_not_allowed": "not allowed here",
    "plugin_integrity_failed": "extension files changed since they were installed",
    "plugin_python_unavailable": "no matching Python on this computer",
    "plugin_backend_failed": "extension stopped",
    "plugin_backend_timeout": "extension timed out",
    "plugin_verb_denied": "this action does not exist",
    "plugin_request_invalid": "invalid arguments",
    "plugin_output_invalid": "invalid reply",
    "plugin_sandbox_unavailable": "no command sandbox on this system",
    "install_source_missing": "extension folder not found",
    # `synth-code notebook` and `/notebook`.
    **dict.fromkeys(
        ("invalid_command", "invalid_limit", "invalid_page", "invalid_query", "invalid_question",
         "invalid_recents", "invalid_revision", "invalid_selection"),
        "invalid arguments",
    ),
    **dict.fromkeys(("unknown_action", "unknown_command"), "this action does not exist"),
    "project_exists": "notebook already exists",
    "missing_project": "no notebook in this project",
    "invalid_project": "notebook not readable",
    "invalid_code_binding": "notebook not readable",
    "invalid_params": "request not valid",
    "stale_project_revision": "notebook changed",
    "stale_navigation": "notebook changed",
    "selection_mismatch": "selection changed",
    "wrong_page": "selection changed",
    "unsupported_project_version": "notebook saved by another version",
    "unsafe_project_path": "notebook folder not usable",
    "project_limit_exceeded": "notebook is full",
    "project_storage_error": "notebook cannot be saved",
    "local_state_unavailable": "private notebook folder not usable",
    "invalid_owner_directory": "private notebook folder not usable",
    "invalid_owner_database": "private notebook folder not usable",
    "wrong_project": "notebook belongs to another project",
    "missing_target": "note not found",
    "missing_page": "page not found",
    "missing_question": "question not found",
    "ambiguous_day": "several pages on this day",
    "capture_conflict": "already captured with other text",
    "capture_in_doubt": "capture not confirmed",
    # `command_result` was asked for a job `command_run` did not start (q6149c7 02B).
    "command_result_unknown_job": "not a command run in this session",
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
    # This computer cannot confine a command, so none runs (bubblewrap.py).
    "script_sandbox_platform_unsupported": "no command sandbox on this system",
    "script_sandbox_bwrap_missing": "Bubblewrap not installed",
    "script_sandbox_bwrap_unusable": "Bubblewrap may not make a sandbox here",
    "script_sandbox_host_sockets_unknown": "open sockets of this computer not readable",
})
_CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_REFUSED_PREVIEW = re.compile(r"(Refused|Research action refused) \(([a-z][a-z0-9_]*)\)")


_NAME_PART = re.compile(r"[^\s\-_./]+|[\s\-_./]+")
_NAME_SUFFIX = re.compile(r" · \d+$")


def fit_name(name: str, width: int) -> str:
    """NAME in WIDTH cells, cut only at a word or hyphen boundary. A name in words loses its end:
    `Craftax Paired…`. An id in one piece keeps the end that tells two apart: `merchant-transactions-export · 2`
    → `merchant-…-export · 2` (qia27 06B read `merchant-transact…`); its middle goes first, then its start.
    A lone word ends with `…`."""
    from .cells import cell_width, clip_words, fit_cells

    if cell_width(name) <= width:
        return name
    match = _NAME_SUFFIX.search(name)
    suffix = match.group(0) if match else ""
    stem = name[: len(name) - len(suffix)]
    if " " in stem.strip():
        return clip_words(stem, width - cell_width(suffix)) + suffix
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
    return known_refusal(code) or code_words(code) or "not applied"


def capital(words: str) -> str:
    """WORDS as the start of a line."""
    return words[:1].upper() + words[1:]


def known_refusal(code: str) -> str | None:
    """The words for CODE, or None for a code only a newer runtime knows: the row then says `Refused` and no more."""
    return REFUSAL_WORDS.get(code) or SIDE_ANGEL_WORDS.get(code) or CODE_LABELS.get(code)


def is_code(text: str) -> bool:
    """True for an identifier such as `run_ended`: no person reads it."""
    return _CODE.fullmatch(text) is not None


def plain_sentence(said: str) -> str:
    """SAID without the code it may open with: `evaluator_exit_1: OSError` says `OSError`, a bare code nothing."""
    left = said.strip()
    while is_code((head := left.partition(":"))[0].strip()):
        left = head[2].strip()
    return left


def refusal_code(line: object) -> str | None:
    """The code of a `Refused (CODE)` preview line, with or without its ` · <path>`."""
    match = _REFUSED_PREVIEW.fullmatch(line.strip().split(" · ", 1)[0]) if isinstance(line, str) else None
    return match.group(2) if match is not None else None


def is_refusal(line: object, code: str) -> bool:
    return refusal_code(line) == code


def plain_refusal(line: str, verb: str = "") -> str:
    """`Refused (plugin_grant_revoked)` → `Read refused · access revoked` (VERB `Read`); a code without
    words reads `Read refused`, and the call's details keep it. Any other line is returned unchanged."""
    refusal, sep, path = line.strip().partition(" · ")
    match = _REFUSED_PREVIEW.fullmatch(refusal)
    if match is None:
        return line
    head = match.group(1) if match.group(1) != "Refused" or not verb else f"{verb} refused"
    # The runtime adds the call's path: `Refused (plugin_grant_revoked) · invoices.csv`.
    return " · ".join(filter(None, (head, known_refusal(match.group(2))))) + sep + path


def code_words(code: str) -> str:
    """CODE as lower-case words for use inside a line: `local_owner` → `local owner`."""
    return " ".join(code.replace("_", " ").replace("-", " ").split())


def said_words(said: str) -> str:
    """SAID with a code as words and a written sentence or a name as it is."""
    return code_words(said) if is_code(said) else said


def event_words(kind: str) -> str:
    """An event kind as words: `tool.approval_pending` → `tool approval pending`."""
    return code_words(kind.replace(".", " "))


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
