"""Terminal rows for typed tool receipts and bounded previews."""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import TypedDict
from unicodedata import category

from rich.segment import Segment
from rich.style import Style

from .cells import cell_width
from .labels import UI_CODE_LABELS, code_label, plain_refusal
from .limits import LIMITS
from .owner_waits import RUNNING, WAITING
from .row_provenance import LineSource, SourcedText, source_of
from .tool_call_paths import GUIDE_SUBJECT
from .tool_phrases import FILE_TOOLS, StepPhrase, command_phrase, file_phrase, tool_kind
from .tool_retries import NOT_NEEDED, RETRIED
from .transcript_wrap import wrap_sourced
from .view import fit_cells, sanitize_text

__all__ = ["ToolView", "output_lines", "step_phrase", "tool_name", "tool_rows", "tool_state_word", "trimmed_preview", "width_cells"]

TOOL_PREVIEW_ROWS = LIMITS.tool_preview_rows


# A target that is a bare tool code (`command_run`, `read_file`), not a command or path.
_TOOL_CODE = re.compile(r"[a-z]+(?:_[a-z]+)+")

# An extension read's target: `invoice-reconcile · read · invoices.csv`.
_EXTENSION_READ = re.compile(r"(?:^| · )read · ")

_REDUNDANT_RECEIPTS = frozenset({"Workspace call completed", "Owner declined workspace change"})


def trimmed_preview(state: str, preview, omitted_lines: int):
    """Drop boilerplate-only receipts; the header already says Completed or Denied."""
    if state not in {"completed", "declined"} or omitted_lines:
        return preview
    non_empty = [line.strip() for line in preview if line.strip()]
    if non_empty and all(line in _REDUNDANT_RECEIPTS for line in non_empty):
        return ()
    return preview


# Runtime e7e08ce56 gives every stepped call a tool row; a settled agent tool reads as what it did
# (`• Set up watcher`, `• Summarized · weekly-import.csv`), never its name (`monitor_create`).
AGENT_TOOL_LABELS: dict[str, str] = {
    "panel_update": "Updated view", "open_side_agent_panel": "Opened panel", "ui_manage": "Arranged views",
    # The view tool settles as `ui` (qvb19: `Completed ui`).
    "ui": "Arranged views",
    "hide_monitor": "Hid check", "queue_to": "Queued message", "notify_user": "Notified you",
    "set_workflow_status": "Set workflow status", "read_journal": "Read journal",
    "group_activity": "Grouped activity", "ungroup_activity": "Ungrouped activity",
    "tool_registry_propose": "Proposed tool",
    "monitor_create": "Set up watcher", "monitor_update": "Updated watcher", "monitor_delete": "Removed watcher",
    "open_tools": "Opened tools", "monitor_list": "Listed watchers", "monitor_test": "Tested watcher", "monitor_templates": "Listed watcher templates",
    "playbook_append_lesson": "Recorded lesson", "playbook_promote": "Promoted playbook",
    "playbook_revise": "Revised playbook", "playbook_rollback": "Rolled back playbook",
    "playbook_strike": "Struck lesson",
    "research_record_append": "Recorded finding", "research_record_withdraw": "Withdrew finding",
    "research_record_query": "Searched findings", "research_record_summary": "Summarized findings",
    "research_record_verify_citations": "Checked citations",
    "compute_figures": "Computed figures",
    "memory_read": "Read memory", "hillclimb_read": "Read Hillclimb results",
    "hillclimb_evidence": "Read Hillclimb evidence", "glyph_summarize": "Summarized",
}


# A view call reads as what its action did (qya19 04B: a read-only `ui observe` read `Arranged views`);
# a layout change, or an action this client does not know, stays `Arranged views`.
_VIEW_ACTION_LABELS = {
    "observe": "Read views",
    "group_activity": "Grouped activity", "group_tools": "Grouped activity",
    "ungroup_activity": "Ungrouped activity",
    # The first call opens the panel and a later one changes it; the action does not say which.
    "swift_panel": "Showed panel",
}


# An automation call by what it does (the tool's own actions): (while it runs, done, asked for).
_AUTOMATION_CALLS: dict[str, tuple[str, str, str]] = {
    "deploy": ("Adding automation", "Added automation", "Add automation"),
    "revise": ("Changing automation", "Changed automation", "Change automation"),
    "pause": ("Pausing automation", "Paused automation", "Pause automation"),
    "resume": ("Resuming automation", "Resumed automation", "Resume automation"),
    "remove": ("Removing automation", "Removed automation", "Remove automation"),
    "validate": ("Checking automation", "Checked automation", "Check automation"),
    "list": ("Reading automations", "Read automations", "Read automations"),
    "inspect": ("Reading automation", "Read automation", "Read automation"),
}


# The notebook's own tools, as the runtime names a call to its server. Such a call ends as completed when the
# notebook refused it too, so a finished row names the call and never says that a page was read.
_NOTEBOOK_SERVER = "synth-notebook · "
_NOTEBOOK_CALLS: dict[str, tuple[str, str, str]] = {
    "notebook_scope": ("Reading what is shared", "Notebook · read what is shared", "Read what is shared"),
    "notebook_search": ("Searching notebook", "Notebook · search", "Search notebook"),
    "notebook_read_revision": ("Reading page", "Notebook · read page", "Read page"),
    "notebook_backlinks": ("Reading links to page", "Notebook · read links to page", "Read links to page"),
    "notebook_scratch_read": ("Reading scratch page", "Notebook · read scratch page", "Read scratch page"),
    "notebook_scratch_append": ("Writing scratch page", "Notebook · write scratch page", "Write scratch page"),
    "notebook_propose_edit": ("Proposing edit", "Notebook · propose edit", "Propose edit"),
    "notebook_evidence_inspect": ("Reading evidence", "Notebook · read evidence", "Read evidence"),
    "notebook_view_read": ("Reading view", "Notebook · read view", "Read view"),
    "notebook_view_preview": ("Trying view", "Notebook · try view", "Try view"),
    "notebook_view_propose": ("Proposing view", "Notebook · propose view", "Propose view"),
    "notebook_view_state": ("Reading view state", "Notebook · read view state", "Read view state"),
    "notebook_view_point": ("Pointing at row", "Notebook · point at row", "Point at row"),
    "notebook_view_request_action": ("Requesting action", "Notebook · request action", "Request action"),
    "notebook_widget_read": ("Reading tool", "Notebook · read tool", "Read tool"),
    "notebook_widget_propose": ("Proposing tool", "Notebook · propose tool", "Propose tool"),
    "notebook_writeup_draft": ("Drafting write-up", "Notebook · draft write-up", "Draft write-up"),
    "notebook_writeup_check": ("Checking write-up", "Notebook · check write-up", "Check write-up"),
    "notebook_lean_try": ("Trying steps in Lean", "Notebook · try steps in Lean", "Try steps in Lean"),
    "notebook_lean_close": ("Trying closing tactics", "Notebook · try closing tactics", "Try closing tactics"),
}
# The tools of our other servers, by the whole name of the call.
_SERVICE_CALLS: dict[str, tuple[str, str, str]] = {
    "synth-index · index_prices": ("Reading Index prices", "Index · read prices", "Read Index prices"),  # release:synth_index
    "synth-index · index_search": ("Searching Index", "Index · search", "Search Index"),  # release:synth_index
    "synth-index · index_read_source": ("Opening Index source", "Index · open source", "Open Index source"),  # release:synth_index
    "synth-index · index_deep_start": ("Starting deep Index search", "Index · start deep search", "Start deep Index search"),  # release:synth_index
    "synth-index · index_search_status": ("Checking Index search", "Index · check search", "Check Index search"),  # release:synth_index
    "synth-index · index_search_result": ("Reading Index result", "Index · read result", "Read Index result"),  # release:synth_index
    "synth-index · index_cancel": ("Cancelling Index search", "Index · cancel search", "Cancel Index search"),  # release:synth_index
}
# A tool of any other server: its name is read as words.
_SERVER_TOOL = re.compile(r"[\w.-]+ · [A-Za-z0-9]+(?:_[A-Za-z0-9]+)+")
# Before the first call the agent looks up what the notebook server offers: `search WORDS`, `describe TOOL`.
_NOTEBOOK_LOOKUP = ("Looking up notebook tools", "Notebook · look up tools", "Look up notebook tools")
_LOOKUPS = ("search ", "describe ")
_EVERY_SERVER = "search "


def _lookup(target: str) -> tuple[str, str, str] | None:
    """The words of a look through tools: those of every server, or of the one that TARGET names."""
    if target.startswith(_EVERY_SERVER):
        words = target.removeprefix(_EVERY_SERVER)
        return f"Looking up tools · {words}", f"Look up tools · {words}", f"Look up tools · {words}"
    server, separator, asked = target.partition(" · ")
    if separator and asked.startswith(_LOOKUPS):
        return f"Looking up {server} tools", f"{server} · look up tools", f"Look up {server} tools"
    return None


def _work_phrase(target: str, subject: object) -> StepPhrase | None:
    """The words of a file or command call, which hold its file or command: `Read audit.csv`."""
    named = subject if isinstance(subject, str) and subject else None
    if target == "command_run":
        return command_phrase(named)
    return file_phrase(target, named) if target in FILE_TOOLS else None


def _phrase(target: str, subject: object, state: str, verb: str) -> tuple[str, str] | None:
    """(verb, target) where the call's own label already is a verb: never `Running Run command`."""
    if (work := _work_phrase(target, subject)) is not None:
        return {"running": ("", work.running), "completed": ("", work.done)}.get(state, (verb, work.done))
    if target.startswith(_NOTEBOOK_SERVER):
        name = target.removeprefix(_NOTEBOOK_SERVER)
        call = _NOTEBOOK_LOOKUP if name.startswith(_LOOKUPS) else _NOTEBOOK_CALLS.get(name)
    else:
        automation = target == "temper_automation" and isinstance(subject, str)
        call = _AUTOMATION_CALLS.get(subject) if automation else _SERVICE_CALLS.get(target) or _lookup(target)
    if call is None:
        return (verb, target.replace("_", " ")) if _SERVER_TOOL.fullmatch(target) else None
    running, done, asked = call
    return {"running": ("", running), "completed": ("", done)}.get(state, (verb, asked))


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


# One word for how far a call got, in its row and in its details.
TOOL_STATE_WORDS: Mapping[str, str] = MappingProxyType({
    RUNNING: "Running",
    WAITING: "Waiting",
    "completed": "Finished",
    "incomplete": "Incomplete",
    "failed": "Failed",
    # One word for the owner's no across card, transcript and footer (qfv31): Denied.
    "declined": "Denied",
    # The runtime superseded the call's proposal: a newer one replaced it; nobody denied it.
    # `Replaced` read as "the file was replaced" beside a reply saying nothing applied (qvb31).
    "replaced": "Superseded",
    "superseded": "Superseded",
    # The owner revoked the extension's access before its approved read ran (qha43).
    "revoked": "Revoked",
    "cancelled": "Cancelled",
    # A conflict the agent put right itself (tool_retries.py).
    RETRIED: "Retried",
    NOT_NEEDED: "Not needed",
})


def tool_state_word(state: str) -> str:
    """The word for STATE. A newer runtime's own state still says that the call is over."""
    return TOOL_STATE_WORDS.get(state, "Ended")


def tool_name(target: str) -> str:
    """`Arrange views` for the call `ui`; a command or a path stays as the agent wrote it."""
    return code_label(target) if target in UI_CODE_LABELS or _TOOL_CODE.fullmatch(target) else target


_WORKING_WORDS_CELLS = 48


def running_words(tool) -> str:
    """What a running call does, in the words of its own row without what it works on: `Reading page`."""
    # An automation's action and a subagent's name are part of the words; a file is not.
    named = tool.get("subject") if tool["target"] in ("temper_automation", "delegate_subagents") else None
    bare = {**tool, "state": RUNNING, "exit_code": None, "duration_ms": None, "subject": named,
            "preview": (), "omitted_lines": 0}
    [(_, segments), *_] = tool_rows(bare, _WORKING_WORDS_CELLS, 0)
    return "".join(part.text for part in segments).removeprefix("• ").rstrip()


def step_phrase(tool: ToolView, width: int) -> StepPhrase:
    """What a call does, without how it ended: the words of its row, for a list that shows the state apart."""
    if (work := _work_phrase(tool["target"], tool.get("subject"))) is not None:
        return work
    running = _bare_words(tool, width, RUNNING).removeprefix(TOOL_STATE_WORDS[RUNNING] + " · ")
    # A call that did not end well is named as it was asked for: `Update view`, never `Updated view`.
    ended = _bare_words(tool, width, "completed" if tool["state"] in (RUNNING, "completed") else tool["state"])
    return StepPhrase(tool_kind(tool["target"]), running, ended.removeprefix(tool_state_word(tool["state"]) + " · "))


def _bare_words(tool: ToolView, width: int, state: str) -> str:
    bare = {**tool, "state": state, "exit_code": None, "duration_ms": None, "preview": (), "omitted_lines": 0}
    [(_, segments), *_] = tool_rows(bare, width, 0)
    return "".join(part.text for part in segments).removeprefix("• ").rstrip()


# The program that runs a script of Code Mode (`code_mode.py`).
CODE_MODE = "synth-js"


class ToolView(TypedDict):
    """What the row of one tool call is drawn from."""

    target: str
    subject: str | None
    state: str
    exit_code: int | None
    duration_ms: int | None
    preview: tuple[str, ...]
    omitted_lines: int


def output_lines(tool: ToolView) -> tuple[str, ...]:
    """What a call printed, for the lines below its row. A refusal reads in words, never its code (qha43:
    `Refused (plugin_grant_revoked)`)."""
    subject = tool.get("subject")
    refused_verb = "Read" if _EXTENSION_READ.search(tool["target"]) else ""
    if tool["target"] == "temper_automation" and isinstance(subject, str) and subject:
        # `Validate preview refused · reason not reported`: the step the call asked for (qya39 09B).
        refused_verb = subject[:1].upper() + subject[1:]
    return tuple(plain_refusal(line, refused_verb) if isinstance(line, str) else line
                 for line in trimmed_preview(tool["state"], tool["preview"], tool["omitted_lines"]))


def tool_rows(tool, width, sequence, files=()):
    # The runtime counts a command that ran as completed, whatever its exit code; its row says that it failed.
    state = "failed" if tool["state"] == "completed" and tool["exit_code"] not in (None, 0) else tool["state"]
    # A finished call is its own state: `• Read audit.csv`.
    verb = ("Ran" if tool["exit_code"] is not None else "") if state == "completed" else tool_state_word(state)
    details = []
    if tool["exit_code"] not in (None, 0):
        details.append(f"exit {tool['exit_code']}")
    if tool["duration_ms"] is not None:
        duration = tool["duration_ms"]
        details.append(f"{duration} ms" if duration < 1000 else f"{duration / 1000:.1f}s")
    target = tool["target"]
    if target.partition(" ")[0] == CODE_MODE:
        target = "script"  # Its source says nothing in half a line. The card and `/event` show all of it.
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
        verb = ("Reading guide ·" if state == "running" else
                "Read guide ·" if state == "completed" else f"{verb} Read guide ·")
    elif not delegated and (target.startswith(_NOTEBOOK_SERVER) or _SERVER_TOOL.fullmatch(target) or _lookup(target) is not None):
        verb, target = _phrase(target, subject, state, verb) or (verb, target)
    elif not delegated and _TOOL_CODE.fullmatch(target):
        phrase = _phrase(target, subject, state, verb)
        named_by_action = phrase is not None and (target == "temper_automation" or _work_phrase(target, subject) is not None)
        file = subject if target in FILE_TOOLS and isinstance(subject, str) else ""
        verb, target = phrase or (verb, code_label(target))
        if file:
            # A narrow row keeps the name of the file.
            words = width_cells(f"• {verb} · " if verb else "• ") + width_cells(target.removesuffix(file))
            room = width - words - sum(width_cells(f" · {detail}") for detail in details)
            target = target.removesuffix(file) + _middle_ellipsis(file, max(LIMITS.tool_row_subject_cells_min, room))
        if isinstance(subject, str) and subject and not named_by_action:
            # `• Record score · mean_reward 5.5`: calls of one kind look alike without it.
            room = width - width_cells(f"• {verb} · {target} · " if verb else f"• {target} · ") - sum(width_cells(f" · {d}") for d in details)
            details.insert(0, _middle_ellipsis(subject, max(LIMITS.tool_row_subject_cells_min, room)))
    if state != "completed" and verb == tool_state_word(state):
        verb += " ·"  # `Waiting · Add automation`: every state stands apart from what the call is.
    if labeled and not target and " " not in verb:
        target = "source"  # `• Summarized source`: a summary with no named source
    elif labeled and not target:
        verb, target = verb.rsplit(" ", 1)[0], verb.rsplit(" ", 1)[-1]  # `• Set up watcher`, no empty target
    elif labeled and state == "completed":
        verb += " ·"
    prefix = f"• {verb} " if verb else "• "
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
                Segment(target, Style(meta={"code": True}) if verb else Style(bold=True)),
                Segment(suffix),
            ),
        )
    ]
    preview = output_lines(tool)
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
