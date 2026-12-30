"""Interactive conversation, history navigation and durable composer state."""

from __future__ import annotations

import curses
import os
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import uuid4

from . import (
    permission_mode,
    terminal_chrome,
    terminal_layout,
    terminal_ux,
)
from .agent_panels import agent_panels
from .arrival import Arrival
from .client import Client
from .command_menu import Menu
from .composer_delivery import ComposerDelivery, DraftRevision
from .edition import (
    EditionUnavailable,
    Feature,
    SubagentsPack,
    feature_available,
    require_feature,
    side_agents_available,
)
from .history_search import history_path
from .image_input import is_slash_command
from .image_preview import PreviewWorker
from .input_owner import (
    EXIT_CONFIRM_HINT,
    WIDER_KEYS,
    AnswerKeys,
    ApprovalGrace,
    ExitConfirm,
    InputOwner,
    InputStack,
)
from .job_tray import job_rows, project_tray, refuse_outlived_stop
from .limits_python import LIMITS as PY_LIMITS
from .live_turns import NOT_STOPPED, LiveTurns, SteeringDraft, SteerRefused, submit, wake_after
from .mention_completion import WorkspacePaths, mention_choices
from .notify import NotifyChange
from .panel_pill import PillOf
from .panel_request import HillclimbMonitorStrip, visible_monitor
from .paste_blob import DraftBlobs, PasteBuffer, pending_draft_status, upload_blob
from .permission_mode import PermissionMode
from .rex_panel_count import RexPanelCount
from .session_status import SessionFacts
from .terminal_chrome import approval_notice as _approval_notice
from .terminal_clipboard import Clipboard, TranscriptSelection
from .terminal_ground import Ground
from .terminal_journal import JOURNAL_ERRORS, TerminalJournal
from .terminal_manager import ManagerComposer
from .terminal_manuscript import ManuscriptMacros
from .terminal_panel_script import waiting
from .terminal_start import terminal
from .terminal_surfaces import TerminalExit, TerminalSurfaces
from .terminal_viewport import TerminalViewport
from .turn_phase import steering_target
from .turn_status import JournalConnection, turn_status
from .type_ahead import NoTypeAhead, TypeAhead, TypeAheadInFlight, parse_position, type_ahead_rows, waiting_messages
from .ui_worker import UiWorker
from .view import (
    _SPLIT_KEYS,
    InputDecoder,
    InputEventKind,
    InputHistory,
    apply_composer_edit,
    clamp_window_size,
    composer_insert,
    composer_line_move,
    composer_paste,
    decode_batch,
    discard_view,
    is_composer_text,
)

if TYPE_CHECKING:
    from .approvals import DecisionReceipt
    from .automation_view import AutomationsView
    from .commands import Dock
    from .terminal_modes import UiMode
    from .terminal_research import ResearchPane
    from .terminal_standing import Spot

__all__ = ["terminal"]

_NO_TRIAL_INPUTS: Mapping[str, str] = MappingProxyType({})


def hillclimb_on(profile: object) -> bool:
    """Whether a session with PROFILE has Hillclimb: the one rule of F5, `/research` and the Mac app."""
    return isinstance(profile, Mapping) and "hillclimb" in (profile.get("plugins") or ())

# Side-agent detail: ←/→ move the newer playbook revision of the diff, Shift+←/→ the older.
_REVISION_KEYS = {
    curses.KEY_LEFT: (-1, False),
    curses.KEY_RIGHT: (1, False),
    curses.KEY_SLEFT: (-1, True),
    curses.KEY_SRIGHT: (1, True),
}


def _safe_resize_term(size: tuple[int, int] | None) -> bool:
    """Apply a bounded curses resize without letting oversized TIOCGWINSZ crash the TUI."""
    try:
        if size is None:
            curses.update_lines_cols()
            return True
        clamped = clamp_window_size(size[0], size[1])
        if clamped is None:
            return False
        curses.resize_term(clamped[0], clamped[1])
        return True
    except curses.error:
        return False


def _modes():
    from . import terminal_modes

    return terminal_modes


def _approvals():
    mod = globals().get("approvals")
    if mod is None:
        from . import approvals as mod

        globals()["approvals"] = mod
    return mod


def _slash():
    mod = globals().get("slash")
    if mod is None:
        from . import slash as mod

        globals()["slash"] = mod
    return mod


def _terminal_research():
    mod = globals().get("terminal_research")
    if mod is None:
        from . import terminal_research as mod

        globals()["terminal_research"] = mod
    return mod


def _terminal_commands():
    mod = globals().get("terminal_commands")
    if mod is None:
        from . import terminal_commands as mod

        globals()["terminal_commands"] = mod
    return mod


def _commands():
    from . import commands

    return commands


def _failed_line(action: str, error: BaseException | str) -> str:
    from .fault_words import failed_line

    return failed_line(action, error)


def _notice(error: BaseException | str) -> str:
    from .fault_words import notice

    return notice(error)


def _failed_hint(deliveries) -> str:
    if not deliveries.failed:
        return ""
    from .composer_failed import failed_hint

    return failed_hint(deliveries)


def _stop_job():
    fn = globals().get("stop_job")
    if fn is None:
        from .job_control import stop_job as fn

        globals()["stop_job"] = fn
    return fn


def _no_failed_input_type() -> type[BaseException]:
    mod = sys.modules.get("synth_code.composer_failed")
    return KeyError if mod is None else mod.NoFailedInput


class _LazyResearchPane:
    """Defer importing `terminal_research` (and its automation/research graph) past Frame 1."""

    def __init__(self, workspace: Path | None, *, read_only: bool) -> None:
        self._workspace = workspace
        self._read_only = read_only
        self._inner: ResearchPane | None = None
        self._evidence_path: Path | None = None
        self._hillclimb_enabled = False
        self._composing = False

    def _ensure(self) -> ResearchPane:
        if self._inner is None:
            pane = _terminal_research().ResearchPane(self._workspace, read_only=self._read_only)
            if self._evidence_path is not None:
                pane.bind_evidence(self._evidence_path)
            if self._hillclimb_enabled:
                pane.set_hillclimb_enabled(True)
            pane.composing = self._composing
            self._inner = pane
        return self._inner

    def bind_evidence(self, path: Path) -> None:
        self._evidence_path = path
        if self._inner is not None:
            self._inner.bind_evidence(path)

    def restore_position(self, saved: object) -> None:
        if isinstance(saved, dict) and not self._read_only:
            self._ensure().restore_position(saved)

    def set_hillclimb_enabled(self, enabled: bool) -> None:
        self._hillclimb_enabled = enabled
        if self._inner is not None:
            self._inner.set_hillclimb_enabled(enabled)

    @property
    def is_open(self) -> bool:
        return False if self._inner is None else self._inner.is_open

    @property
    def focused(self) -> bool:
        return False if self._inner is None else self._inner.focused

    @focused.setter
    def focused(self, value: bool) -> None:
        if self._inner is not None:
            self._inner.focused = value
        elif value:
            self._ensure().focused = value

    @property
    def composing(self) -> bool:
        return self._composing if self._inner is None else self._inner.composing

    @composing.setter
    def composing(self, value: bool) -> None:
        self._composing = value
        if self._inner is not None:
            self._inner.composing = value

    @property
    def showing_trial(self) -> bool:
        return False if self._inner is None else self._inner.showing_trial

    @property
    def reading(self) -> bool:
        return False if self._inner is None else self._inner.reading

    @property
    def rhodes_detail(self):
        return None if self._inner is None else self._inner.rhodes_detail

    @property
    def notice(self) -> str:
        return "" if self._inner is None else self._inner.notice

    @property
    def offset(self) -> int:
        return 0 if self._inner is None else self._inner.offset

    @offset.setter
    def offset(self, value: int) -> None:
        if self._inner is not None:
            self._inner.offset = value

    def is_typing_query(self) -> bool:
        return False if self._inner is None else self._inner.is_typing_query()

    def close(self) -> None:
        if self._inner is not None:
            self._inner.close()

    def leave_index(self) -> None:
        if self._inner is not None:
            self._inner.leave_index()

    def position(self) -> dict[str, object] | None:
        return None if self._inner is None else self._inner.position()

    def composer_disclosure_row(self, width: int):
        if self._inner is None:
            return None
        return self._inner.composer_disclosure_row(width)

    def progress(self, width: int, room: int):
        if self._inner is None:
            return []
        return self._inner.progress(width, room)

    def wait_ms(self, now: float) -> int | None:
        if self._inner is None:
            return None
        return self._inner.wait_ms(now)

    def poll(self, submit_fn, now: float) -> bool:
        return self._ensure().poll(submit_fn, now)

    def toggle_open(self) -> bool:
        return self._ensure().toggle_open()

    def ask(self, request) -> str:
        return self._ensure().ask(request)

    def rows(self, width: int):
        return self._ensure().rows(width)

    def title(self, *, width: int | None = None) -> str:
        return self._ensure().title(width=width)

    def handle_key(self, key):
        return self._ensure().handle_key(key)

    def back(self) -> None:
        if self._inner is not None:
            self._inner.back()

    def __getattr__(self, name: str):
        return getattr(self._ensure(), name)


def __getattr__(name: str):
    """Keep the command and picker APIs available without loading them on attach."""
    if name == "operator":
        from .operator import operator

        return operator
    if name == "approvals":
        return _approvals()
    if name == "slash":
        return _slash()
    if name == "terminal_research":
        return _terminal_research()
    if name == "terminal_commands":
        return _terminal_commands()
    if name == "stop_job":
        return _stop_job()
    if name == "terminal_modes":
        return _modes()
    if name in ("Permissions", "UiMode"):
        return getattr(_modes(), name)
    if name in ("Blocks", "PanelNames", "open_row"):
        from . import terminal_blocks

        return getattr(terminal_blocks, name)
    if name in ("Footer", "FooterAccounting", "accounting_enabled"):
        from . import terminal_footer

        return getattr(terminal_footer, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _rex_hooks(viewer: object, server: str | None):
    """Only a Rex pane needs the hooks command and its client."""
    if viewer is not None or not os.environ.get("REX_BLOCK"):
        return nullcontext()
    from .rex_cli import hooks_beside

    return hooks_beside(viewer, server)


def _terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, after_first_paint=None, *, clipboard_factory=Clipboard,
    trial_environ: Mapping[str, str] = _NO_TRIAL_INPUTS,
    rex_server: str | None = None, attached: bool = False, ground: Ground = Ground.UNKNOWN,
    reload_program: str | None = None, take_draft: Callable[[], str | None] = lambda: None,
    opening_stream=None,
):
    wake = inp.wake
    research_pane = _LazyResearchPane(Path(workspace) if workspace else None, read_only=client.viewer is not None)
    if workspace and client.viewer is None:
        history = history_path(client.state, workspace)
        research_pane.bind_evidence(client.state / "rollout-pins" / history.name)
        research_pane.restore_position(saved.get("research_position"))
    try:
        with (
            ExitStack() as post_paint_stack,
            (nullcontext(opening_stream) if opening_stream is not None
             else client.subscribe(wake=wake, with_history=True)) as subscription,
        ):
            return _run_terminal(
                screen, client, saved, save, workspace, take_panel_request, inp, prompt,
                version_label, subscription, wake, after_first_paint,
                clipboard_factory=clipboard_factory, trial_environ=trial_environ, rex_server=rex_server,
                attached=attached, ground=ground, research_pane=research_pane, reload_program=reload_program,
                take_draft=take_draft, wait_for_opening_history=opening_stream is not None,
                post_paint_stack=post_paint_stack,
            )
    finally:
        research_pane.leave_index()


def _run_terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, subscription, wake, after_first_paint=None, *,
    clipboard_factory=Clipboard, trial_environ: Mapping[str, str], rex_server: str | None = None,
    attached: bool = False, ground: Ground, research_pane: ResearchPane | _LazyResearchPane,
    reload_program: str | None = None, take_draft: Callable[[], str | None],
    wait_for_opening_history: bool = False, post_paint_stack: ExitStack | None = None,
):
    from .terminal_footer import Footer, FooterAccounting, accounting_enabled

    def submit_waking(*args, **kwargs):
        return wake_after(submit(*args, **kwargs), wake)

    transcript_painted = False
    first_frame = True
    rex_hooks_started = False
    footer_accounting, bar_panels = FooterAccounting(), None
    # Rex is offered on macOS only, so a missing one is no news elsewhere.
    rex_panels = RexPanelCount() if client.viewer is None and sys.platform == "darwin" else None
    preview_worker = PreviewWorker(submit_waking)
    deliveries = ComposerDelivery(saved.get("pending_inputs", []), submit_waking)
    manager = ManagerComposer(
        client.run, saved.get("manager_composer") if client.viewer is None else None,
        defer_empty=True,
    )
    manager_workspace = Path(workspace) if workspace else None
    ui_jobs = UiWorker(submit_waking)
    clipboard = clipboard_factory(ui_jobs)
    run_switch = None
    skills_job = None
    failed_seen = len(deliveries.failed)
    checked_receipts = None
    decision_receipt: DecisionReceipt | None = None
    type_ahead = TypeAhead(saved.get("authored_inputs"))
    retry_shown = ""
    # Where the arrow keys stand in the groups above the message box.
    tray_selection: Spot | None = None
    saved_standing = saved.get("standing")
    standing = None

    def ensure_standing():
        nonlocal standing
        if standing is None:
            from .terminal_standing import StandingStack

            standing = StandingStack(saved_standing)
        return standing
    stop_candidate = None
    # The row the owner asked to stop: if it settles before `y`, the refusal is journaled (06B).
    stop_row = None
    followed_job = None
    agent_ui = saved.get("agent_ui", "on")
    frame_cache: dict[str, object] = {}
    force_redraw = True
    input_history = InputHistory()
    live = LiveTurns()
    steering_operation = submitted_turn = None
    unanswered_view = None
    seen_rows = terminal_layout.SeenRows()  # so `↓ N new` counts only rows never shown
    commands = saved.get("commands", [])
    overlay_command = pending_command = pending_draft = pending_operation = ""
    trace = saved.get("trace", False)
    styles = terminal_layout.palette(reported=ground)
    decoder = InputDecoder()
    approval_grace = ApprovalGrace(time.monotonic)
    answers = AnswerKeys(time.monotonic)
    exit_confirm = ExitConfirm(time.monotonic)
    ux = terminal_ux.TerminalUx(
        saved, screen, history_file=history_path(client.state, workspace) if workspace else None,
        journal_prompts=lambda: input_history.entries,
        blobs=DraftBlobs(client),
    )
    panels = agent_panels(saved.get("seen_findings", {}), client.edition, lazy=True)
    _SPLIT_KEYS.setdefault("\x1b[15~", curses.KEY_F5)
    _SPLIT_KEYS.setdefault("\x1b[[E", curses.KEY_F5)
    journal = TerminalJournal(client, input_history, live, panels, subscription)
    def show_automations(view: AutomationsView) -> None:
        panels.set_automations(view)
        # The drawer draws from live state, not from a journal event.
        journal.live_revision += 1

    automations = None
    automation_keys = None
    held_automations = None

    def ensure_automations():
        nonlocal automations, automation_keys
        if automations is None:
            from .terminal_automation_feed import AutomationFeed
            from .terminal_automation_keys import AutomationKeys

            automations = AutomationFeed(client, submit_waking, show_automations)
            automation_keys = AutomationKeys()
        return automations, automation_keys

    # The run's subagents pack switch, from the active profile the runtime journals (SYN-6299).
    def pack() -> SubagentsPack:
        return SubagentsPack.of(journal.profile)

    surfaces = TerminalSurfaces(
        client, wake, workspace=Path(workspace) if workspace else None, worker=ui_jobs,
        subagents_pack=pack, rex_server=rex_server,
        automations=lambda: None if automations is None else automations.snapshot(),
    )
    panel_names: dict[str, str] = {}
    hillclimb_monitors = HillclimbMonitorStrip()
    viewport = TerminalViewport(journal, commands, surfaces)
    feeds = None
    manuscript = ManuscriptMacros(Path(workspace) if workspace and client.viewer is None else None)
    workspace_paths = WorkspacePaths(Path(workspace) if workspace else None)

    def composer_choices(text):
        """Slash commands for ``/…``, workspace paths for a trailing ``@…`` (SYN-6455)."""
        if not text:
            return Menu()
        if text.startswith("/"):
            offered = _slash().offered(
                text, client.edition, pack(), Path(workspace) if workspace else None, moments=moments(),
                authored=[record["payload"].get("summary", "") for record in commands],
            )
            if offered.choices:
                return offered
        return Menu(tuple(mention_choices(text, workspace_paths)))

    def moments():
        """What the session is in the middle of, for the top of the slash menu."""
        from .command_menu import Moment

        holds = {
            Moment.APPROVAL: surfaces.approval_pending,
            Moment.WORKING: bool(live.active),
            Moment.FAILED: bool(deliveries.failed),
            Moment.PAUSED: bool(journal.resumable) and client.viewer is None,
            Moment.QUEUED: bool(typed_ahead),
            Moment.SUBAGENTS: bool(panels.subagent_summary()),
            Moment.EMPTY: not journal.timeline,
        }
        return {moment for moment, now in holds.items() if now}
    selection = TranscriptSelection()
    status = saved.get("view_warning", "") or ux.warning
    trial_notice = ""
    offset = saved.get("offset", 0)
    follow = saved.get("follow", True)
    draft = saved.get("draft", "")
    caret = min(len(draft), saved.get("caret", len(draft)))
    selected = saved.get("event", 0)
    detail_offset = saved.get("detail_offset", 0)
    overlay = ""
    card = None

    def ensure_card():
        nonlocal card
        if card is None:
            from .companion_card import CompanionCard

            card = CompanionCard()
        return card

    last_workflow_inspection = ""
    # `/context` rows docked above the composer; the transcript stays in view (`Dock`).
    dock: Dock | None = None
    dock_scroll = None
    tool_overlay = False
    saved_operation = saved.get("operation")
    arrival = Arrival.of(attached=attached, restored=bool(saved_operation))
    operation = saved_operation or uuid4().hex
    draft_steering = SteeringDraft.restore(saved.get("draft_steering"), operation) if draft else None
    # The undelivered input last put back into the draft; while the draft still holds its
    # exact text, sending it reuses the input's id (`DraftRevision.RESEND`).
    restored_input = None
    pending = None
    pending_feedback = None
    feedback_attempt = None
    # A project's panel script waits for the person's answer. Its folder is known only with a workspace.
    active_mode: UiMode = None if client.viewer is not None or workspace is None else waiting(Path(workspace))
    completion_draft = None
    completion_index = 0
    dismissed = False
    reviewed = None
    paste_origin = None
    paste_buffer: PasteBuffer | None = None
    if prompt is not None:
        submitted_turn = uuid4().hex
        try:
            deliveries.enqueue(prompt, submitted_turn)
        except (OSError, ValueError) as error:
            draft, caret = prompt, len(prompt)
            status = pending_draft_status(error)
        selected, trace, follow = 0, False, True

    def remember_command():
        """One record per authored command: a kept draft retried under the same operation updates it."""
        payload = {"summary": _slash().public_command(draft), "operation": operation}
        if commands and commands[-1]["payload"].get("operation") == operation:
            commands[-1]["payload"] = payload
            return
        commands.append({"seq": journal.cursor, "kind": "terminal.command", "payload": payload})

    share_manager = (
        client.viewer is None and save is not discard_view and manager_workspace is not None
        and client.run.startswith("code-") and isinstance(getattr(client, "state", None), Path)
    )

    def store_view():
        if share_manager:
            manager.sync_draft(client.state, writing=True)
        kept, position, identity = input_history.for_resume(draft, caret, operation)
        retain_draft = True if not kept.lstrip().startswith("/") else _slash().retain_draft(kept)
        save(
            {
                "commands": commands,
                "pending_inputs": deliveries.snapshot(),
                "authored_inputs": type_ahead.snapshot(),
                "manager_composer": manager.snapshot() if manager.has_state else None,
                "seen_findings": panels.seen,
                "agent_ui": agent_ui,
                "standing": standing.snapshot() if standing is not None else saved_standing,
                "research_position": research_pane.position(),
                "notify": ux.notifier.mode.value,
                "draft": kept if retain_draft else "",
                "caret": position if retain_draft else 0,
                "event": selected,
                "trace": trace,
                "offset": offset,
                "follow": follow,
                "detail_offset": detail_offset,
                "operation": identity,
                "draft_steering": draft_steering.to_dict() if (
                    retain_draft and kept and draft_steering is not None
                    and draft_steering.operation == identity
                ) else None,
            }
        )

    def finish_picker(result):
        commands[-1]["payload"].update(result)
        viewport.invalidate()
        store_view()

    def apply_result(result):
        """Apply a registry command's typed result to the view; returns the status row."""
        nonlocal overlay, selected, detail_offset, trace, follow, dock, dock_scroll, active_mode
        cmds = _commands()
        if isinstance(result, _modes().Opened):
            active_mode, overlay, selected = _modes().open_mode(result, ui_jobs), "", 0
            return ""
        if isinstance(result, cmds.Dock):
            from . import terminal_dock

            dock, dock_scroll = result, terminal_dock.DockScroll()
            return ""
        if isinstance(result, cmds.Overlay):
            ensure_card().show(result)
            overlay, selected, detail_offset = result.text, 0, 0
            return ""
        if isinstance(result, cmds.StatusRow):
            return result.text
        if isinstance(result, cmds.Layout):
            surfaces.command(result.action)
            return ""
        if isinstance(result, cmds.Panel):
            group = result.group.value
            if not result.close:
                panels.open(group)
            elif panels.group == group:
                panels.open(None)
            return ""
        if isinstance(result, cmds.AskFiles):
            panels.open(None)
            return research_pane.ask(result)
        if isinstance(result, cmds.SelectEvent):
            if not 1 <= result.seq <= cursor:
                raise ValueError(f"No event {result.seq} in this run (latest is {cursor})")
            overlay, selected, detail_offset = "", result.seq, 0
            return status
        if isinstance(result, NotifyChange):
            status_line = ux.set_notify(result)
            store_view()
            return status_line
        if result is cmds.View.SIDEBAR:
            panels.open(None if panels.group == "side" else "side")
        elif result is cmds.View.TRACE:
            trace, follow, overlay, selected = True, True, "", 0
        elif result is cmds.View.BACK:
            trace, follow, overlay, selected = False, True, "", 0
            panels.open(None)
        return status

    def fill_draft(filled):
        """Put a new request in the composer, under a new authored id. Only the next Enter sends it."""
        nonlocal draft, caret, operation, restored_input, overlay, detail_offset, status
        draft, caret, operation = filled.text, len(filled.text), uuid4().hex
        restored_input = None
        overlay, detail_offset, status = filled.overlay, 0, filled.status
        input_history.reset()
        store_view()

    glyph_preview = surfaces.glyph_preview

    def input_stack():
        """This key's owners, innermost first (SYN-6439)."""
        focused = surfaces.focused_approval
        return InputStack.of({
            InputOwner.SELECTION: bool(selection.rows),
            InputOwner.TOOL_DETAIL: surfaces.tool_selected is not None,
            InputOwner.JOB_FOLLOW: followed_job is not None or overlay_command == "Job",
            InputOwner.TRAY: tray_selection is not None or stop_candidate is not None,
            InputOwner.GROUP_FOCUS: surfaces.group_focus is not None,
            InputOwner.PICKER: active_mode is not None,
            InputOwner.COMPLETIONS: bool(choices) and not dismissed,
            InputOwner.GLYPH_PREVIEW: bool(glyph_preview.opened or glyph_preview.focus),
            InputOwner.OVERLAY: bool(overlay) and not tool_overlay and overlay_command != "Job",
            InputOwner.DOCK: dock is not None,
            InputOwner.APPROVAL: (
                not (draft or panels.focused or research_pane.focused)
                and focused is not None and inline_visible and shown_card == (focused.effect, focused.digest)
            ),
            InputOwner.PANEL: panels.group is not None or research_pane.is_open,
            InputOwner.EVENT_DETAIL: bool(shown),
            InputOwner.JOURNAL: trace,
            InputOwner.TURN: bool(current_turn),
            InputOwner.DRAFT: bool(draft),
        })

    def close_owner(owner, *, interrupt=False):
        """Close one popup or view; ``owner`` comes from ``input_stack()``."""
        nonlocal overlay, overlay_command, tool_overlay, followed_job, tray_selection
        nonlocal stop_candidate, active_mode, dismissed, selected, trace, follow, dock
        if owner is InputOwner.SELECTION:
            selection.clear()
        elif owner is InputOwner.TOOL_DETAIL:
            surfaces.close_tool()
            if tool_overlay:
                overlay, overlay_command, tool_overlay = "", "", False
        elif owner is InputOwner.JOB_FOLLOW:
            followed_job, overlay, overlay_command = None, "", ""
        elif owner is InputOwner.TRAY:
            tray_selection, stop_candidate = None, None
        elif owner is InputOwner.GROUP_FOCUS:
            surfaces.group_focus = None
        elif owner is InputOwner.PICKER:
            active_mode = _modes().back(active_mode, finish_picker, cancel=interrupt)
        elif owner is InputOwner.COMPLETIONS:
            dismissed = True
        elif owner is InputOwner.GLYPH_PREVIEW:
            glyph_preview.close()
        elif owner is InputOwner.OVERLAY:
            overlay, overlay_command = "", ""
        elif owner is InputOwner.DOCK:
            dock = None
        elif owner is InputOwner.PANEL:
            if research_pane.is_open:
                research_pane.back()
            else:
                panels.back()
        elif owner is InputOwner.EVENT_DETAIL:
            selected = 0
        elif owner is InputOwner.JOURNAL:
            trace, follow = False, True
        else:
            raise ValueError(f"input owner {owner.value} has no close action")

    while True:
        manager_changed = manager.advance(client, manager_workspace, submit_waking, store_view)
        if manager_changed and not manager.active:
            status = manager.status
        changed, restored, error_status = deliveries.advance(client, draft)
        if restored is not None:
            draft, caret, operation = restored.text, len(restored.text), restored.identity
            restored_input = restored
            input_history.reset()
            status = error_status
            retry_shown = ""
        elif len(deliveries.failed) > failed_seen:
            # Announce a new failure once; afterwards `failed_hint` is the status fallback,
            # so the parked input never owns the status line.
            status = _failed_hint(deliveries)
        elif error_status and not deliveries.failed:
            # Not failed, so the delivery status is its retry count; remember the
            # exact value shown so it clears once the retry settles.
            status = retry_shown = error_status
        elif retry_shown and status == retry_shown:
            status = retry_shown = ""
        failed_seen = len(deliveries.failed)
        if (cancel_status := live.drain_cancels(status)) is not None:
            status = cancel_status
        if (copy_status := clipboard.drain()) is not None:
            status = copy_status
        status = type_ahead.poll(status)
        if run_switch is not None and (switched := run_switch.drain()) is not None:
            if isinstance(switched, _commands().SwitchRun):
                store_view()
                return switched.run
            status = switched
        if skills_job is not None and (skills_answer := skills_job.drain()) is not None:
            status = apply_result(skills_answer)
        if changed:
            store_view()
        if pending is not None and pending.done():
            from .job_control import JobControlRefused, refusal_record
            from .terminal_agent_keys import unsent_message

            if not pending.cancelled() and isinstance(refusal := pending.exception(), JobControlRefused):
                # One lasting transcript line per refusal; the status line also shows it.
                commands.append(refusal_record(refusal, journal.cursor))
            result_overlay, status = _terminal_commands().command_result(client, pending, pending_command)
            if result_overlay is not None:
                overlay, overlay_command, detail_offset = result_overlay, pending_command, 0
            if (unsent := unsent_message(pending_draft, pending_operation, pending, live)) is not None:
                status = unsent.status
                if not draft:
                    restored_input = unsent.draft
                    draft, operation, caret = restored_input.text, restored_input.identity, len(restored_input.text)
            pending = None
            pending_command = pending_draft = pending_operation = ""
        if pending_feedback is not None and pending_feedback.done():
            feedback = require_feature(Feature.FEEDBACK)
            try:
                receipt = pending_feedback.result()
            except feedback.FeedbackError as error:
                status = _notice(error)
                if not error.uncertain:
                    feedback_attempt = None
            except Exception as error:  # noqa: BLE001 -- Keep the composer usable on a worker failure.
                status = _failed_line("Feedback not sent", error)
            else:
                status = f"Feedback sent · {receipt['report_id']}"
                feedback_attempt = None
            pending_feedback = None
        if getattr(inp, "resumed", False):
            inp.resumed = False
            force_redraw = True
            screen.clearok(True)
            surfaces.refresh_resume()
        win_size = inp.window_size()
        if win_size is not None and win_size != screen.getmaxyx() and _safe_resize_term(win_size):
            force_redraw = True
        height, width = screen.getmaxyx()
        if take_panel_request():
            research_pane.close()
            panels.open("side")
        if (added := take_draft()) is not None:
            # What the person wrote stays, and the added text starts its own line.
            fill_draft(_commands().FillDraft(f"{draft}\n{added}" if draft else added, "Added to message", overlay))
        if first_frame and wait_for_opening_history:
            wait_initial = getattr(subscription, "wait_initial_history", None)
            if callable(wait_initial):
                wait_initial(timeout=PY_LIMITS.terminal_initial_wait_seconds)
        status, journal_status = journal.update(status, steering_operation, surfaces.observe)
        previous_manager_status = manager.status
        if manager.observe_profile(journal.profile_revision) and status == previous_manager_status:
            status = manager.status
        if manager.observe_accepted(journal.timeline):
            # Core recorded this draft as sent, from here or another client (qua3).
            store_view()
            if status in (previous_manager_status, "Manager draft retained"):
                status = manager.status
        if share_manager and manager.adopt_shared(client):
            store_view()
        viewport.inspection.handoffs.refresh(
            client, active=viewport.inspection.reading_receipts, through=journal.history_at,
            gaps=journal.delivery_gaps, live=journal.connection is JournalConnection.LIVE, submit=submit_waking,
        )
        journal.refresh_activity(submit_waking)
        journal.refresh_totals(submit_waking)
        if deliveries.failed:
            receipts = (journal.cursor, len(journal.timeline), tuple(deliveries.failed))
            if receipts != checked_receipts:
                checked_receipts = receipts
                old_hint = _failed_hint(deliveries)
                if deliveries.reconcile_admissions(journal.timeline):
                    if status == old_hint:
                        status = _failed_hint(deliveries)
                    failed_seen = len(deliveries.failed)
                    store_view()
        else:
            checked_receipts = None
        defer_frame1_rpcs = (
            first_frame and not surfaces.approval_pending and not surfaces.mounted_panel_count
        )
        if defer_frame1_rpcs:
            surfaces._defer_next_rpcs = True
        surfaces.update()
        if surfaces.approval_pending and manager.yield_to_approval():
            store_view()
        if not first_frame:
            feed, keys = ensure_automations()
            feed.poll(journal.cursor, journal.automation_cursor)
        panels.drafting = bool(draft)
        panels.asking_turn = asked.source_turn if (asked := surfaces.focused_approval) is not None else None
        if automation_keys is not None and automation_keys.made is not None:
            status = automation_keys.standing(status, panels.automations)
        if (decided := surfaces.take_decision_message()) is not None:
            approvals_mod = _approvals()
            status = "" if isinstance(decided, approvals_mod.DecisionInTalk) else decided
            decision_receipt = approvals_mod.DecisionReceipt(
                status, frozenset(card.effect for card in surfaces.approvals.cards),
                max((event.sequence for event in journal.timeline), default=0),
            )
        elif decision_receipt is not None and status == decision_receipt.message and decision_receipt.spent(
            (card.effect for card in surfaces.approvals.cards), reversed(journal.timeline),
        ):
            status, decision_receipt = "", None
        if surfaces.side_panel_requested:
            surfaces.side_panel_requested = False
            if not surfaces.approval_pending:
                research_pane.close()
                panels.open("side")
        research_pane.set_hillclimb_enabled(hillclimb_on(journal.profile))
        # The first paint always schedules a wake. Start closed-pane inventory
        # on that wake, after the owner can read the transcript.
        if (not first_frame or research_pane.is_open) and research_pane.poll(submit_waking, time.monotonic()):
            journal.live_revision += 1
        if trial_notice and status == trial_notice:
            status = trial_notice = research_pane.notice if research_pane.showing_trial else ""
        else:
            trial_notice = ""
        panel_open = panels.group is not None or research_pane.is_open
        if panel_open and width < terminal_layout.SPLIT_WIDTH and surfaces.focused_approval is not None:
            # An open list and a waiting card do not both fit here, and only the card waits for the person.
            research_pane.close()
            panels.open(None)
            panel_open = False
        shown_draft = manager.text if manager.active else draft
        shown_caret = manager.caret if manager.active else caret
        panes = terminal_layout.geometry(
            height, width, panel_open, mounted=surfaces.side,
            draft=shown_draft, caret=shown_caret, state=client.state, preview_worker=preview_worker,
        )
        content_width, view = panes.core_width, panes.capacity
        disclosure_row = research_pane.composer_disclosure_row(
            content_width,
        )
        view = max(1, view - int(disclosure_row is not None))
        retained_jobs = job_rows(surfaces.host_sources)
        jobs = [job for job in retained_jobs if job.active]
        if followed_job is not None:
            current = next((job for job in retained_jobs if job.selection_key == followed_job), None)
            if surfaces.approval_pending or current is None:
                followed_job, overlay, overlay_command = None, "", ""
            else:
                overlay = current.detail
                if not current.active:
                    followed_job = None
        history_inserted, status, selected = journal.apply_history_requests(status, selected)
        if history_inserted:
            viewport.invalidate()
        shown = journal.inspect(selected, submit_waking)
        job_ids = [job.selection_key for job in jobs]
        if draft or manager.active or overlay or shown or panels.group:
            stop_candidate = None
        if panels.group == "automations" and panels.detail:
            ensure_standing().see(panels.selected)
        if standing is not None or not first_frame or jobs or saved_standing or automations is not None or tray_selection is not None:
            from .automation_standing import StandingGroup

            current_standing = ensure_standing()
            current_standing.hold(
                None if automations is None or automations.latest is None else automations.latest[0],
                time.monotonic(),
                () if agent_ui == "off" else surfaces.agent_ui_kept_ids(PillOf.AUTOMATION),
            )
            stack = current_standing.frame(
                job_ids, tray_selection, width=content_width, view=view, waits=surfaces.approval_pending)
            if tray_selection not in stack.spots:
                tray_selection = None
            chosen_job = tray_selection.entry if tray_selection and tray_selection.group is StandingGroup.JOBS else None
            tray, _, stop_candidate, painted_stop = project_tray(
                jobs, job_ids, chosen_job, stop_candidate, client, stack.job_lines, content_width - 2,
                blocked=surfaces.approval_pending, stop_row=stop_row,
            )
            stood = stack.paint(tray)
        else:
            stack = None
            chosen_job = None
            tray, painted_stop, stood = [], None, []
        view -= len(stood)
        cursor, profile, profile_revision = journal.cursor, journal.profile, journal.profile_revision
        shown_monitor = visible_monitor(client, journal.workflow)
        if journal.workflow is None:
            shown_monitor = hillclimb_monitors.update(client, cursor, surfaces.host_mounts)
        view = max(1, view - bool(shown_monitor))
        current_turn = live.current(submitted_turn)
        # These workers load the notebook and panel runtimes. Let the journal
        # get a frame on screen before those imports contend with the renderer.
        if not first_frame and (macros := manuscript.refresh(current_turn, submit_waking)) is not None:
            viewport.hold_manuscript(macros)
        if automations is not None and automations.latest is not None and automations.latest != held_automations:
            held_automations = automations.latest
            viewport.hold_automations(*held_automations)
        # The first transcript paint wakes the loop. Both feeds read the full
        # timeline on first refresh, including tool events from saved history.
        if feeds is None and transcript_painted and journal.timeline and client.viewer is None:
            from .inline_view_rows import InlineFeed
            from .result_card_rows import ResultFeed

            feeds = InlineFeed(client), ResultFeed(client)
        if feeds is not None:
            inline_feed, result_feed = feeds
            if (views := inline_feed.refresh(journal.timeline, submit_waking)) is not None:
                viewport.hold_inline(views)
            if (cards := result_feed.refresh(journal.timeline, submit_waking)) is not None or result_feed.ticks():
                viewport.hold_results(cards)
        # 03D: a side agent answering the owner is work too; steering and Stop still act on Core.
        side_turn = live.answering_owner() if current_turn is None else None
        working_turn = side_turn or current_turn
        typed_ahead = type_ahead.entries(
            deliveries, live.queued_inputs, current_turn, journal.timeline,
            live.queued_steer_targets, paused=journal.core_paused,
        )
        typed_rows = type_ahead_rows(typed_ahead)
        surfaces.set_approvals_held(answers.held)
        viewport.hold_queued(waiting_messages(typed_ahead))
        view = max(1, view - len(typed_rows))
        if dock is not None:
            from . import terminal_dock

            docked = dock_scroll.paint(dock.render(content_width), view - terminal_dock.TRANSCRIPT_ROWS_MIN)
        else:
            docked = []
        view = max(1, view - len(docked))
        agent_binding = journal.model_bindings({})[0]
        side_models = journal.side_model_bindings()
        if not (panel_open or dock or surfaces.approval_pending or active_mode or shown_monitor or overlay or shown):
            trials = research_pane.progress(content_width, view)
            stood = [*stood, *trials]
            view -= len(trials)
        if completion_draft != draft:
            completion_draft, completion_index, dismissed = draft, 0, False
        offered = (
            composer_choices(draft)
            if not dismissed
            and not manager.active
            and active_mode is None
            and not panels.focused
            and not research_pane.focused
            else Menu()
        )
        choices = offered.choices
        # A project script can require review on the very first frame. Only the plain composer skips pickers.
        picker = []
        if active_mode is not None:
            picker, active_mode, status = _modes().rows(
                active_mode, client, profile, content_width, finish_picker, status, height=view
            )
            if bar_panels is None and isinstance(active_mode, _modes().Blocks):
                from .terminal_blocks import PanelNames

                bar_panels = PanelNames()
        carded = surfaces.carded(covered=bool(overlay or shown or choices or picker or panes.side_only))
        offset = viewport.update(
            panes, view, offset, follow=follow, trace=trace, side_models=side_models,
            carded=carded,
        )
        projected, side = viewport.projected, viewport.side_rows
        if draft or manager.active or shown or panel_open or active_mode is not None or (overlay and not tool_overlay):
            surfaces.close_tool()
        tool_detail = surfaces.tool_detail(journal, viewport, content_width)
        if tool_detail is not None:
            overlay, overlay_command = tool_detail
            tool_overlay = True
        elif tool_overlay:
            overlay, overlay_command, tool_overlay = "", "", False
        ui_clear = not (overlay or shown or manager.active or surfaces.approval_pending or active_mode or
                        choices or picker)
        glyph_permitted = ui_clear and not (
            draft or panes.side_only or panel_open or trace or stop_candidate is not None
            or paste_buffer is not None or surfaces.agent_ui_pending is not None or agent_ui == "off"
        )
        glyph_preview.reconcile(permitted=glyph_permitted)
        mounted_side, mounted_inline, agent_prompt, shown_card = surfaces.compose_frame(
            width, panes, view, legacy=panel_open, protected=not ui_clear,
            inspecting=bool(overlay or shown or choices or picker or panes.side_only),
            allow_agent=ui_clear and agent_ui != "off" and glyph_preview.opened is None,
            stop_pending=stop_candidate is not None, timeline=journal.timeline,
            current_turn=current_turn, live=live, draft_active=bool(draft),
        )
        if glyph_permitted and surfaces.host_focus is None and tray_selection is None and surfaces.group_focus is None:
            mounted_side = glyph_preview.decorate(mounted_side)
            mounted_inline = glyph_preview.decorate(mounted_inline)
        turn_works = working_turn is not None and working_turn in live.active
        command_line = terminal_chrome.command_line(status, turn_works)
        if journal.timeline:
            if unanswered_view is None:
                from .unanswered import UnansweredView

                unanswered_view = UnansweredView()
            unanswered = unanswered_view.current(journal.cursor, journal.timeline)
        else:
            unanswered = None
        if (
            not (ui_clear and follow) or current_turn is not None or draft or typed_ahead or deliveries.failed
            or pending is not None or client.viewer is not None or trace or panel_open or dock is not None
            or stop_candidate is not None or tray_selection is not None or surfaces.group_focus is not None
            or side_turn is not None or manager.has_state
        ):
            unanswered = None  # Enter belongs to something else, or the question is asked already.
        status_free = terminal_layout.status_row_free(
            shaded="user-turn" in styles,
            working=turn_works or bool(command_line) or unanswered is not None,
            recipient=manager.active or manager.has_state or not follow,
            workflow=bool(shown_monitor),
            inline=bool(mounted_inline),
        )
        view = max(1, view - len(mounted_inline)) + terminal_layout.idle_status_rows(height) * status_free
        panels.offset = terminal_layout.side_offset(side, panels.offset, panes.capacity, detail=panels.detail)
        end_offset = max(0, len(projected) - view)
        offset = terminal_layout.follow_window(len(projected), view, offset, follow=follow).offset
        if ui_clear and agent_ui != "off":
            agent_row = surfaces.agent_ui_position(viewport)
            if agent_row is not None:
                follow, offset = False, min(agent_row, end_offset)
        tool_selection_permitted = not (
            draft or shown or overlay or panel_open or active_mode is not None or surfaces.approval_pending
        )
        if card is not None:
            overlay, overlay_command = card.project(overlay, overlay_command, content_width, view, keys=not draft)
        visible = viewport.visible_transcript(
            overlay=overlay, shown=shown, overlay_command=overlay_command, detail_offset=detail_offset,
            offset=offset, capacity=view, width=content_width, panel_open=panel_open,
            tool_selection_permitted=tool_selection_permitted,
        )
        body, visible_groups, visible_tools = visible.rows, visible.groups, visible.tools
        detail_offset = visible.detail_offset
        mode = (
            "Event detail · /back" if shown else "Journal · /back" if trace
            else "" if draft else ("" if card is None else card.hint)
        )
        if glyph_preview.opened:
            body = glyph_preview.rows(view, content_width)
            visible_groups, visible_tools = {}, {}
        selection_frame = (offset, content_width)
        selectable = not (
            panes.side_only or overlay or shown or trace or panel_open or
            surfaces.approval_pending or active_mode is not None or picker or choices or draft
            or glyph_preview.opened or manager.active
        )
        # Passive inline results have no key bindings. Keep decision prompts and focused panels in charge.
        inspectable = (
            ui_clear and not (panel_open or trace or glyph_preview.opened or selection.rows
                              or agent_prompt is not None or shown_card is not None
                              or tray_selection or stop_candidate or surfaces.group_focus or surfaces.host_focus
                              or paste_buffer is not None or answers.held is not None or panes.side_only)
        )
        if inspectable or viewport.inspection.active:
            body = viewport.inspect(
                body, visible_groups, offset, view, content_width, typed_ahead,
                can_edit=inspectable and not draft and client.viewer is None,
            )
        if viewport.inspection.active:
            mode, visible_tools, visible_groups = viewport.inspection.hint, {}, {}
        if selectable:
            selection.paint(body, selection_frame)
        else:
            selection.clear()
        waiting_label = surfaces.waiting_approval_label(current_turn) if current_turn else ""
        applying_decision = bool(current_turn and surfaces.applying_approval_decision(current_turn))
        frame_now = time.time()
        window = terminal_layout.follow_window(len(projected), view, offset, follow=follow)
        seen_rows.observe(window, len(projected), journal.cursor)
        if inp.window_size() not in (None, (height, width), win_size):
            # The terminal resized while this frame was being composed. Painting it
            # would lay out the old geometry on the new screen (a torn frame), so
            # compose again at the new size instead.
            continue
        read_accounting = transcript_painted and accounting_enabled(
            client.viewer, profile, journal.connection, journal_status,
        )
        accounting = footer_accounting.update(submit_waking, time.monotonic(), read_accounting)
        local_panels = () if first_frame else surfaces.panel_tray(submit_waking, frame_now)
        local_panel_labels = surfaces.measurement_panel_labels(local_panels) if local_panels else {}
        if local_panels:
            from .terminal_automations import automation_panel_names

            # Names stay once seen: a closed and reopened panel keeps its name, not its id (qha39).
            panel_names |= automation_panel_names(local_panels, local_panel_labels)
        if automations is not None and panel_names:
            automations.name_panels(panel_names)
        footer = Footer.project(
            profile, journal.models, live.active.get(current_turn), workspace, accounting,
            status=turn_status(
                live, working_turn, journal.timeline,
                actor=terminal_chrome.working_agent(live, working_turn), stoppable=side_turn is None,
                work=viewport.running_words(working_turn),
                awaiting_approval=bool(waiting_label), applying_decision=applying_decision,
                connection=journal.connection,
                delivery_gaps=journal.delivery_gaps,
                pending_approvals=surfaces.undecided_approvals,
                approval_since=surfaces.undecided_approval_since(),
            ),
            now=frame_now,
            rex_panels=rex_panels.update(client, submit_waking, time.monotonic()) if rex_panels and not first_frame else None,
            panel_surfaces=bar_panels.unopened(local_panels, active_mode) if bar_panels is not None else local_panels,
            panel_labels=local_panel_labels,
            mounted_panels=surfaces.mounted_panel_count,
            hidden_panels=len(surfaces.frame.hidden) if surfaces.frame is not None else 0,
            panel_jobs=retained_jobs,
            stale_panel_sources=frozenset(
                identity for identity, source in surfaces.host_sources.items()
                if source.pack.manifest.id == "jobs" and source.health.value == "stale"
            ),
            service_tiers=journal.service_tiers,
            extra_folder=journal.extra_folder,
            in_box=journal.in_box,
            model_picker=getattr(client, "model_ui_picker", None),
            rate_limits=getattr(client, "rate_limit_tracker", None),
            auto_allow=getattr(client, "auto_allow", False) is True,
        )
        client.session_facts = SessionFacts(
            footer.model, footer.effort, footer.accounting.settled_micros, len(jobs),
        )
        welcome = (
            not body and not projected and not (overlay or shown or trace or picker or choices or current_turn)
            and not (glyph_preview.opened or manager.active or surfaces.approval_pending or panel_open)
            and journal.history_at is not None and client.viewer is None and workspace is not None
        )
        welcome_warning = False
        if welcome:
            folder = Path(workspace)
            if folder.is_relative_to(Path.home()):
                folder = Path("~") / folder.relative_to(Path.home())
            health = panels.side_health() if side_agents_available(client.edition, pack()) else (0, 0, 0)
            body = terminal_layout.welcome_rows(profile, folder, footer.model, health, content_width, view)
            welcome_warning = bool(body and health[1])
        research_pane.composing = bool(draft or surfaces.approval_pending or active_mode or overlay)
        research_rows = research_pane.rows(panes.side_width) if research_pane.is_open else ()
        research_pane.offset = terminal_layout.side_offset(
            research_rows, research_pane.offset, panes.capacity, detail=research_pane.reading)
        inline_visible = terminal_layout.draw(
            screen,
            styles,
            version_label=version_label,
            arrival=arrival,
            agent_binding=agent_binding,
            active_core_model=live.core_model_label(),
            status=(
                (_approval_notice(surfaces.approvals, footer.status) if surfaces.has_approvals else "")
                or journal_status
                or (manager.status if manager.active else terminal_chrome.asked_notice(status, draft))
                or surfaces.status or str(surfaces.approvals_unavailable or "") or _failed_hint(deliveries)
            ),
            draft=shown_draft,
            body=body,
            mode=mode,
            hidden_badge=surfaces.hidden_badge,
            panes=panes,
            side=research_rows if research_pane.is_open else (side if panels.group else mounted_side),
            side_offset=research_pane.offset if research_pane.is_open else (panels.offset if panels.group else 0),
            roster=panels.roster_rows(panes.side_width)
            if panes.side_start is not None and not (panel_open or research_pane.is_open) and ui_clear else (),
            panel_title=research_pane.title(width=panes.side_width) if research_pane.is_open else (panels.title(width=panes.side_width) if panels.group else "Views"),
            mounted_inline=mounted_inline,

            panel_group="research" if research_pane.is_open else panels.group,
            subagents=panels.subagent_summary(),
            subagents_attention=panels.subagents_attention(),
            summary=(
                "" if journal.history_at is None or welcome_warning
                else terminal_layout.side_footer_summary(panels.side_summary(), client.edition, pack())
            ),
            picker=picker,
            workflow=shown_monitor,
            recipient=(
                manager.label if manager.active
                else seen_rows.indicator(window, journal.cursor) or command_line or ("To Core" if manager.has_state else "")
                or (unanswered.label if unanswered is not None else "")
            ),
            type_ahead=typed_rows, dock=[*docked, *stood], footer=footer,
            status_free=status_free,
            choices=choices,
            headings=offered.headings,
            completion_index=completion_index,
            cache=frame_cache,
            force=force_redraw,
            rex_tools=surfaces.rex_tools,
            visible_tools=visible_tools,
            disclosure_row=disclosure_row,
            inspecting=viewport.inspection.active or (
                surfaces.approval_pending and (research_pane.focused or panels.focused)
            ),
            panel_focused=research_pane.focused or panels.focused,
        )
        if card is not None:
            card.flush(body if not panes.side_only and not picker else ())
        glyph_preview.observe_paint([
            *(mounted_side[:panes.capacity] if panes.side_start is not None and not panels.group else ()),
            *(mounted_inline if inline_visible else ()),
        ] if glyph_permitted else ())
        # A visible approval behind the focused pane is not a keyboard target.
        if viewport.inspection.active or panels.focused or research_pane.focused:
            shown_card = agent_prompt = None
        elif inline_visible:
            approval_grace.observe(shown_card)
        if transcript_painted:
            ux.notifier.observe(turn_running=bool(live.active), approval_waiting=surfaces.approval_pending)
        if not transcript_painted and journal.history_at is not None:
            transcript_painted = True
            if not saved_operation:
                store_view()
            if after_first_paint is not None:
                after_first_paint()
            wake()
        elif first_frame:
            # The journal may still be connecting. Local panels can already open.
            wake()
        was_first_frame = first_frame
        first_frame = False
        if not rex_hooks_started and post_paint_stack is not None:
            rex_hooks_started = True
            post_paint_stack.enter_context(_rex_hooks(client.viewer, rex_server))
        force_redraw = False
        now = time.monotonic()
        deadlines = (
            decoder.timeout_ms(now), deliveries.timeout_ms(now),
            None if card is None else card.refresh_ms, answers.timeout_ms(),
            footer_accounting.wait_ms(now, read_accounting),
            rex_panels.wait_ms(now) if rex_panels and not was_first_frame else None,
            research_pane.wait_ms(now),
            *(feed.wait_ms(now) for feed in feeds or ()),
            1000 if tray and any(job.started_at_ns is not None for job in jobs) else None,
            surfaces.live_timeout_ms(now),
            automations.timeout_ms() if automations is not None else None,
            standing.timeout_ms(now) if standing is not None else None,
            _modes().wait_ms(active_mode) if active_mode is not None else None,
            1000 if viewport.side_clock is not None else None,
            footer.status.next_tick_ms(footer.now),
        )
        wait_ms = min((timeout for timeout in deadlines if timeout is not None), default=None)
        did_resize = inp.poll(0 if viewport.rewrapping else wait_ms)
        prior = (draft, caret, selected, offset, follow, detail_offset, panels.group, research_pane.position())
        command_count = len(commands)
        paste_at_start = paste_origin
        original_draft = paste_at_start[0] if paste_at_start is not None else prior[0]
        paste_aborted = False
        decoder.script_keys = active_mode is not None and isinstance(active_mode, _modes().Blocks)
        decoded = [(InputEventKind.RESIZE, 0)] if did_resize else []
        if inp.buf:
            decoded.extend(decode_batch(inp, decoder, time.monotonic))
        elif timed_out := decoder.on_timeout(time.monotonic()):
            decoded.append((timed_out, 0))
        editing_withdrawal = False
        released = None
        if not decoded and answers.timeout_ms() == 0:
            released = answers.take()  # It stood alone: now it is an answer.
            decoded.append((InputEventKind.KEY, released.key))
        for kind, stroke in decoded:
            if kind is InputEventKind.EOF:
                if paste_origin is not None:
                    draft, caret, operation = paste_origin
                store_view()
                return None
            if kind is InputEventKind.RESIZE:
                _safe_resize_term(inp.window_size())
                force_redraw = True
                shown_card = painted_stop = agent_prompt = None
                glyph_preview.observe_paint(())
                continue
            if (kind is InputEventKind.KEY and stroke == "e" and inspectable and not draft
                    and client.viewer is None and (recalled := viewport.inspection.edit())):
                fill_draft(_commands().FillDraft(recalled, "", ""))
                editing_withdrawal = True
                continue
            if editing_withdrawal and kind is InputEventKind.KEY and stroke in (10, 13, "\n", "\r"):
                continue  # Only a new key after the recalled draft has painted can send it.
            if viewport.inspection.consume(kind, stroke):
                continue
            if answers.held is not None:
                entered = kind is InputEventKind.KEY and stroke in (10, 13, "\n", "\r")
                if kind in (InputEventKind.ESC, InputEventKind.INTERRUPT):
                    answers.take()
                    continue
                if entered and answers.held.needs_enter:
                    released = answers.take()
                    stroke = released.key
                elif kind not in (InputEventKind.WHEEL_UP, InputEventKind.WHEEL_DOWN, InputEventKind.LEFT_PRESS):
                    draft, caret, _ = composer_insert(draft, caret, answers.take().key)
                    stop_candidate = None
                    answers.typed()
                    if entered:
                        continue  # Typed in one go: it stands in the message box, and nothing is sent.
            was_typing = answers.typing
            if released is None and kind in (InputEventKind.KEY, InputEventKind.PASTE_TEXT) and (
                kind is InputEventKind.PASTE_TEXT or isinstance(stroke, str) or stroke in (10, 13)
            ):
                answers.typed()
            if manager.active:
                if kind in (InputEventKind.ESC, InputEventKind.DETACH, InputEventKind.INTERRUPT) or (
                    kind is InputEventKind.KEY and stroke == curses.KEY_F7
                ):
                    manager.close()
                    status = "Manager draft retained" if manager.text else ""
                    store_view()
                    continue
                if kind is InputEventKind.KEY and stroke in (10, 13, "\n", "\r"):
                    manager.begin(client, manager_workspace, submit_waking, store_view, journal.timeline)
                    follow = True
                    store_view()
                    continue
                if kind not in (InputEventKind.WHEEL_UP, InputEventKind.WHEEL_DOWN) and not (
                    kind is InputEventKind.KEY and stroke in (12, 18, "\x0c", "\x12")
                ):
                    if manager.edit(kind, stroke):
                        store_view()
                    continue
            if kind is InputEventKind.LEFT_PRESS:
                if not ui_clear or draft or panes.side_only or panels.group or force_redraw:
                    continue
                column, row = stroke
                left = 2 if panes.core_end >= 20 else 0
                if not left <= column < panes.core_end:
                    continue
                for group, line in visible_groups.items():
                    if row == line + 2:
                        surfaces.group_focus = group
                        surfaces.select_group(" ", visible_groups)
                        surfaces.group_focus = None
                        follow = False
                        break
                continue
            if kind in (InputEventKind.WHEEL_UP, InputEventKind.WHEEL_DOWN):
                if glyph_preview.opened:
                    glyph_preview.navigate(kind, stroke, permitted=glyph_permitted)
                    continue
                step = -3 if kind is InputEventKind.WHEEL_UP else 3
                if panes.side_start is not None and stroke >= panes.side_start:
                    terminal_layout.move_panel(panels, side, panes.capacity, step)
                elif shown or overlay:
                    detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
                elif dock is not None and dock_scroll.move(step):
                    continue
                else:
                    offset = terminal_layout.scroll(offset, projected, view, step)
                    follow = offset >= len(projected) - view
                    if step < 0 and offset == 0:
                        journal.request_earlier(submit_waking)
                continue
            if glyph_preview.opened and kind in (InputEventKind.PASTE_MODE, InputEventKind.PASTE_CANCEL):
                continue
            if kind is InputEventKind.PASTE_MODE:
                glyph_preview.focus = None
                paste_origin = (draft, caret, operation) if stroke else None
                if not stroke and paste_buffer is not None and active_mode is None:
                    panels.focused = False
                    draft, caret, refusal = composer_paste(
                        draft, caret, paste_buffer.take(), partial(upload_blob, client)
                    )
                    if refusal is not None:
                        status = refusal.message
                paste_buffer = PasteBuffer() if stroke else None
                continue
            if kind is InputEventKind.PASTE_CANCEL:
                if paste_origin is not None:
                    draft, caret, operation = paste_origin
                paste_origin = paste_buffer = None
                paste_aborted = True
                status = "Incomplete paste discarded"
                continue
            if kind in (InputEventKind.KEY, InputEventKind.PASTE_TEXT, InputEventKind.EDIT):
                exit_confirm.disarm()
            if kind is InputEventKind.INTERRUPT:
                # Ctrl+C unwinds one level: an open popup closes before the turn is cancelled.
                target = input_stack().interrupt()
                if target is InputOwner.COMPOSER:
                    # Nothing left to unwind: a second Ctrl+C inside the window detaches.
                    if exit_confirm.press():
                        store_view()
                        surfaces.close_cleanly()
                        return None
                    status = EXIT_CONFIRM_HINT
                    continue
                if target is InputOwner.TURN:
                    try:
                        status = live.request_cancel(ui_jobs, client, "", current_turn)
                    except JOURNAL_ERRORS as error:
                        status = _failed_line(NOT_STOPPED, error)
                elif target is InputOwner.DRAFT:
                    draft, caret = "", 0
                    input_history.reset()
                else:
                    close_owner(target, interrupt=True)
                continue
            if kind in (InputEventKind.ESC, InputEventKind.DETACH):
                if kind is InputEventKind.DETACH and stroke:
                    # Ctrl+D is the explicit detach chord; it still closes pickers first.
                    target = input_stack().detach()
                    if target is not InputOwner.COMPOSER:
                        close_owner(target)
                        continue
                    if (
                        draft, caret, selected, offset, follow, detail_offset, panels.group
                    ) != prior or len(commands) != command_count:
                        store_view()
                    surfaces.close_cleanly()
                    return None
                # Esc closes the innermost owner and never detaches.
                target = input_stack().escape()
                if target is InputOwner.DRAFT:
                    status = terminal_chrome.CLEARS_DRAFT
                elif target is InputOwner.COMPOSER:
                    status = "Ctrl+D or /exit detaches"
                else:
                    close_owner(target)
                continue
            if glyph_preview.navigate(
                kind, stroke, permitted=(
                    glyph_permitted and not draft and not selection.rows
                    and tray_selection is None and surfaces.group_focus is None
                    and surfaces.host_focus is None
                ),
            ):
                continue
            if kind is InputEventKind.PASTE_TEXT:
                if paste_buffer is not None:
                    paste_buffer.feed(stroke)
                elif active_mode is None:
                    panels.focused = False
                    draft, caret, refusal = composer_insert(draft, caret, stroke)
                    if refusal is not None:
                        status = refusal.message
                continue
            if kind is InputEventKind.EDIT:
                if active_mode is None:
                    panels.focused = False
                    draft, caret, _ = apply_composer_edit(draft, caret, stroke)
                continue
            if kind is not InputEventKind.KEY:
                if kind is InputEventKind.CHORD and active_mode is not None and isinstance(active_mode, _modes().Blocks):
                    active_mode.chord(stroke)
                continue
            # Raw control characters share the editor's ASCII shortcuts. Unicode
            # text stays a string and cannot compare equal to a curses key code.
            key = stroke
            if isinstance(stroke, str) and not is_composer_text(stroke):
                if not stroke.isascii():
                    continue
                key = ord(stroke)
            if key == curses.KEY_F7 and not (
                active_mode is not None or surfaces.approval_pending or overlay or shown
                or panels.focused or research_pane.focused or glyph_preview.opened
            ):
                try:
                    manager.open(client, manager_workspace, persistent=save is not discard_view)
                except ValueError as error:
                    status = _notice(error)
                else:
                    store_view()
                continue
            if active_mode is not None and isinstance(active_mode, _modes().Permissions):
                active_mode, status = _modes().permission_key(
                    active_mode, key, client, profile, profile_revision, status, ui_jobs
                )
                continue
            if research_pane.is_typing_query() and active_mode is None:
                outcome = research_pane.handle_key(key)
                if outcome.notice:
                    status = outcome.notice
                if outcome.command is None:
                    continue
                if draft:  # Pasted text goes there also while the panel has the keys.
                    status = "Send or clear the text below, then type the command again"
                    continue
                # This Enter goes on, and runs the command as if it was typed below.
                draft, caret, operation = outcome.command, len(outcome.command), uuid4().hex
                research_pane.focused = False
            if completion_draft != draft:
                completion_draft, completion_index, dismissed = draft, 0, False
                offered = composer_choices(draft) if active_mode is None and not panels.focused else Menu()
                choices = offered.choices
            if curses.KEY_F6 == key and active_mode is None:
                if selected and pending is None and client.viewer is None and feature_available(Feature.REVIEW_WORKFLOW):
                    from .workflow_explain import native_review_overlay

                    pending = submit_waking(native_review_overlay, client, selected, journal.cursor)
                    pending_command = "Workflow inspection"
                elif last_workflow_inspection:
                    overlay, overlay_command, detail_offset = last_workflow_inspection, "Workflow inspection", 0
                continue
            if key == 12:
                force_redraw = True
                continue
            if key == 18:
                from .relaunch import reload_refusal

                if refused := reload_refusal(reload_program):
                    status = refused
                    continue
                store_view()
                return TerminalExit.RELOAD
            if active_mode is not None:
                active_mode, status, replacement = _modes().mode_key(
                    active_mode, key, client, profile, profile_revision, finish_picker, status, ui_jobs
                )
                if replacement is not None:
                    draft, caret = replacement, len(replacement)
                continue
            # The card owns its keys only while it is painted, focused and innermost with an empty draft. A key
            # answers it, or another question, only when it stands alone after the card was read; else it is text.
            question, read = None, True
            if input_stack().owns_approval_key(stroke):
                question = shown_card
                read = approval_grace.settled(shown_card) and surfaces.approvals.offers(stroke)
            elif not draft and key in ("y", "n") and inline_visible and agent_prompt is not None and (
                agent_prompt == surfaces.agent_ui.revision
            ):
                question = "agent", agent_prompt
            elif stop_candidate is not None and stop_candidate == painted_stop and key in ("y", "n") and not (
                draft or overlay or shown or panels.group or surfaces.approval_pending
            ):
                question, was_typing = ("stop", stop_candidate), False  # The key before it asked this question.
            if question is not None and released is None and read and not was_typing:
                answers.hold(stroke, question)
                continue
            if released is not None and question == released.question and (
                stroke in WIDER_KEYS and not released.needs_enter
            ):
                answers.ask_enter(released)
                continue
            if (question is not None and released is None) or (released is not None and question != released.question):
                draft, caret, _ = composer_insert(draft, caret, stroke)
                continue
            if question is not None and question == shown_card:
                if (message := surfaces.approval_key(stroke, painted=shown_card, input_kind=kind)) is not None:
                    status = message
                    shown_card = None
                continue
            if (
                dock is not None and not (overlay or shown or choices or panels.focused or research_pane.focused)
                and dock_scroll.press(key)
            ):
                continue
            if (inspectable and key in (15, 20) and surfaces.tool_selected is None
                    and viewport.start_inspection(key, body, offset, visible_groups)):
                continue
            if (tool_selection_permitted and not tray_selection
                    and surfaces.select_tool(key, visible_tools, journal=journal)):
                detail_offset = 0
                if (panel := surfaces.tool_follow.opened_panel()) is not None:
                    try:
                        from .terminal_blocks import open_row

                        status = apply_result(open_row(panel, client))
                    except (OSError, ValueError) as error:
                        status = _notice(error)
                continue
            if (
                not draft and key in ("y", "n") and inline_visible and agent_prompt is not None
                and agent_prompt == surfaces.agent_ui.revision
            ):
                surfaces.agent_command("accept" if key == "y" else "reject")
                agent_prompt = None
                continue
            if not (draft or overlay or shown or panels.group or surfaces.approval_pending) and (
                stop_candidate is not None or (stack is not None and stack.spots)
            ):
                selected_job = jobs[job_ids.index(chosen_job)] if chosen_job in job_ids else None
                can_stop_job = selected_job is not None and selected_job.can_stop(client)
                if stop_candidate is not None:
                    if key == "y":
                        outlived = stop_row is not None and stop_candidate not in job_ids
                        if outlived and painted_stop != stop_candidate:
                            # The prompt was not on screen: the key answers nothing (qjb27 06B).
                            pass
                        elif outlived and pending is None:
                            pending = submit_waking(refuse_outlived_stop, client, stop_row)
                            pending_command = "Stop job"
                        elif not (stop_candidate == painted_stop == chosen_job and can_stop_job):
                            status = "The selected job is no longer available to stop"
                        elif pending is None:
                            pending = submit_waking(_stop_job(), client, selected_job)
                            pending_command = "Stop job"
                    stop_candidate = None
                    continue
                if key == "x" and selected_job is not None:
                    if can_stop_job:
                        stop_candidate, stop_row = chosen_job, selected_job
                    else:
                        status = "Job source is read-only"
                    continue
                if key == curses.KEY_DOWN or (tray_selection is not None and key == curses.KEY_UP):
                    tray_selection = stack.next(tray_selection, 1 if key == curses.KEY_DOWN else -1)
                    continue
                if tray_selection is not None and selected_job is None and key in (10, 13):
                    if tray_selection.entry is None:
                        ensure_standing().toggle(tray_selection.group)
                        store_view()
                    else:
                        research_pane.close()
                        panels.open("automations")
                        panels.open_automation(tray_selection.entry)
                        tray_selection = None
                    continue
                if selected_job is not None and key in (10, 13, "f"):
                    followed_job = selected_job.selection_key
                    overlay, overlay_command = selected_job.detail, "Job"
                    tray_selection, detail_offset = None, 0
                    continue
            if key in (curses.KEY_SR, curses.KEY_SF) and selectable and not draft:
                surfaces.group_focus = None
                selection.move(body, -1 if key == curses.KEY_SR else 1, selection_frame)
                continue
            if key == 25 and not (overlay or shown or panels.group or surfaces.approval_pending):
                status = (
                    clipboard.copy(selection.text(), label="Selection")
                    if selection.rows
                    else clipboard.copy_last_reply(journal.timeline, client)
                )
                continue
            if not draft and surfaces.select_group(key, visible_groups):
                if key in (10, 13, 20, " "):
                    follow = False
                continue
            if not draft and not (overlay or shown or panels.group) and surfaces.navigate(key):
                continue
            if key == curses.KEY_BTAB and not panels.focused:
                # SYN-6439: completions own Shift+Tab; an approval holds it; YOLO needs Enter.
                if choices and not dismissed:
                    completion_index = (completion_index - 1) % len(choices)
                    continue
                if surfaces.approval_pending:
                    status = "Answer the approval before changing permissions"
                    continue
                modes = _slash().permission_modes(client.edition)
                held = permission_mode.current(profile)
                if held is not PermissionMode.YOLO and PermissionMode.YOLO in modes:
                    active_mode = _modes().Permissions(modes.index(PermissionMode.YOLO))
                    status = "Enter enables YOLO · Esc keeps Manual"
                    continue
                mode = PermissionMode.MANUAL if held is PermissionMode.YOLO else PermissionMode.YOLO
                try:
                    status = _slash().permissions(client, profile, profile_revision, mode)
                except (ValueError, OSError) as error:
                    status = _notice(error)
                continue
            if draft and isinstance(key, str):
                panels.focused = False
                # Only inspection can take a letter from a draft. In particular x
                # cannot cancel a running trial while the owner is composing.
                if research_pane.rhodes_detail is None or key not in ("c", "[", "]", " ", "v"):
                    research_pane.focused = False
            if research_pane.is_open and key == 9 and not choices:
                research_pane.focused = not research_pane.focused
                continue
            if research_pane.is_open and research_pane.focused and not choices:
                if key == curses.KEY_F5:
                    research_pane.close()
                    continue
                if research_pane.reading and key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                    # Leave overlap for both scroll markers so no evidence row is skipped.
                    step = max(1, panes.capacity - 2)
                    research_pane.offset = terminal_layout.scroll(
                        research_pane.offset, research_rows, panes.capacity,
                        step if key == curses.KEY_NPAGE else -step,
                    )
                    continue
                outcome = research_pane.handle_key(key)
                if outcome.handled:
                    if outcome.notice:
                        status = outcome.notice
                        trial_notice = status if research_pane.showing_trial else ""
                    continue
                if key in (10, 13):
                    continue
                if isinstance(key, str) or apply_composer_edit(draft, caret, key)[2]:
                    research_pane.focused = False
            if panels.group and key == 9 and not choices:
                panels.focused = not panels.focused
                continue
            pressed = None
            if not choices and (automation_keys is not None or (panels.focused and panels.group == "automations")):
                feed, keys = ensure_automations()
                pressed = keys.press(key, panels, feed.control)
            if pressed is not None:
                journal.live_revision += 1
            elif not choices:
                from .terminal_agent_keys import agent_key

                pressed = agent_key(key, panels, live, ui_jobs, client, draft=draft)
            if pressed is not None:
                status = pressed.status
                if pressed.act is not None:
                    if pending is None:
                        pending = submit_waking(pressed.act)
                    else:
                        status = "Another action is still running"
                if pressed.draft is not None:
                    draft, caret = pressed.draft, len(pressed.draft)
                    store_view()
                continue
            if (
                panels.focused
                and panels.group == "side"
                and panels.detail
                and not choices
                and key == "b"
            ):
                panels.toggle_playbook()
                continue
            if panels.focused and (
                isinstance(key, str)
                or (
                    not (panels.detail and not choices and key in _REVISION_KEYS)
                    and apply_composer_edit(draft, caret, key)[2]
                )
            ):
                panels.focused = False
            if choices:
                if key in (curses.KEY_UP, curses.KEY_DOWN):
                    step = 1 if key == curses.KEY_DOWN else -1
                    completion_index = (completion_index + step) % len(choices)
                    continue
                if key in (9, 10, 13):
                    draft, consumed, hint = _modes().complete(draft, key, choices[completion_index])
                    caret = len(draft)
                    if consumed:
                        completion_draft, dismissed = draft, True
                        status = hint or status
                        continue
            if curses.KEY_F5 == key:
                if research_pane.toggle_open():
                    panels.open(None)
                    if research_pane.notice:
                        status = research_pane.notice
                        trial_notice = status if research_pane.showing_trial else ""
                continue
            if curses.KEY_F4 == key:
                research_pane.close()
                feed, _ = ensure_automations()
                feed.refresh()
                panels.open(None if panels.group == "automations" else "automations")
            elif key in (2, curses.KEY_F2, curses.KEY_F3) and side_agents_available(client.edition, pack()):
                research_pane.close()
                group = "subagents" if curses.KEY_F3 == key else "side"
                panels.open(
                    None if panels.group == group else group, finding=group == "side"
                )
            elif (
                panels.focused
                and not choices
                and key in (curses.KEY_UP, curses.KEY_DOWN)
            ):
                step = 1 if key == curses.KEY_DOWN else -1
                terminal_layout.move_panel(panels, side, panes.capacity, step)
            elif panels.focused and not choices and key in (10, 13):
                panels.enter()
                if (agent := panels.playbook_agent()) is not None:
                    try:
                        panels.load_playbook(client.playbook(agent))
                    except (OSError, ValueError) as error:
                        from .conversation import side_agent_name

                        status = _failed_line(f"{side_agent_name(agent)} playbook not read", error)
                store_view()
            elif (
                panels.focused
                and panels.detail
                and not choices
                and key in _REVISION_KEYS
            ):
                step, older = _REVISION_KEYS[key]
                panels.pick_revision(step, older=older)
            elif (
                key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
                and panes.side_start is not None
            ):
                direction = 1 if key == curses.KEY_NPAGE else -1
                terminal_layout.move_panel(panels, side, panes.capacity, direction * panes.capacity)
            elif key == 4:
                surfaces.close_cleanly()
                return None
            elif (edited := ux.composer_key(key, draft)) is not None:
                if edited.draft != draft:
                    draft, caret, operation = edited.draft, len(edited.draft), uuid4().hex
                status = edited.status_line
                if edited.editor_ran:
                    surfaces.refresh_resume()
            elif key in (10, 13) and overlay and not draft and card is not None and (acted := card.enter()) is not None:
                if isinstance(acted, _commands().FillDraft):
                    fill_draft(acted)
                else:
                    status = acted.text
            elif overlay and not draft and card is not None and (acted := card.press(key, ux.suspended)) is not None:
                status = acted.text
            elif (shown or overlay) and key in (curses.KEY_DOWN, curses.KEY_UP):
                step = 1 if key == curses.KEY_DOWN else -1
                detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
            elif (shown or overlay) and key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
                step = max(1, view - 2) * (1 if key == curses.KEY_NPAGE else -1)
                detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                direction = -1 if key == curses.KEY_UP else 1
                # A multi-line draft moves between its lines before recalling history.
                caret, moved = composer_line_move(draft, caret, direction)
                if moved:
                    continue
                # A key batch may edit the draft immediately before entering history.
                held_operation = input_history.operation
                entering = input_history.index is None and direction < 0
                history_operation = uuid4().hex if entering and draft and draft != original_draft else operation
                if recalled := input_history.move(direction, draft, caret, operation=history_operation):
                    if (parts := input_history.recalled_parts()) is None:
                        draft, caret = recalled
                        if input_history.index is None and held_operation is not None:
                            # Down restored the authored draft. Only subsequent edits change its id.
                            operation = held_operation
                            original_draft = draft
                        else:
                            operation = uuid4().hex
                    else:
                        change = ux.recall(parts, draft)
                        input_history.preview = change.draft
                        if change.draft != draft:
                            draft, caret = change.draft, len(change.draft)
                            operation = uuid4().hex
                        status = change.status_line or status
            elif key == curses.KEY_PPAGE:
                follow = False
                offset = max(0, offset - max(1, view - 2))
                if offset == 0 and not (shown or overlay or selected):
                    journal.request_earlier(submit_waking)
            elif key == curses.KEY_NPAGE:
                offset = min(max(0, len(projected) - view), offset + max(1, view - 2))
                follow = offset >= len(projected) - view
            elif apply_composer_edit(draft, caret, key)[2]:
                draft, caret, _ = apply_composer_edit(draft, caret, key)
            elif key in (10, 13) and not draft and unanswered is not None and pending is None:
                from .unanswered import ask_again

                submitted_turn = unanswered.operation
                pending = submit_waking(ask_again, client, unanswered)
                pending_command, status, unanswered = "Send again", "Sending…", None
            elif key in (10, 13) and draft.strip():
                if restored_input is not None:
                    operation = (
                        restored_input.identity
                        if restored_input.revision(draft) is DraftRevision.RESEND
                        else uuid4().hex
                    )
                elif (
                    (original_draft and draft != original_draft and not paste_aborted)
                    or (
                        commands
                        and commands[-1]["payload"].get("operation") == operation
                        and commands[-1]["payload"].get("summary") != draft
                    )
                ):
                    operation = uuid4().hex
                try:
                    slash_command = is_slash_command(draft)
                    # Any submitted input replaces an open `/context` dock.
                    dock = None
                    outcome = None
                    old_pending = pending
                    if not slash_command:
                        deliveries.enqueue(
                            draft, operation, steering_target(current_turn, journal.timeline)
                        )
                        wake()
                        overlay, selected, trace, follow = "", 0, False, True
                        submitted_turn = operation
                        status = ""
                    else:
                        from .terminal_agent_keys import addressed

                        cmds = _commands()
                        slash_mod = _slash()
                        command = slash_mod.typed(draft, client.edition, pack(), Path(workspace) if workspace else None)
                        result = addressed(slash_mod.dispatch(command, client), live)
                        if isinstance(result, cmds.Feedback):
                            if pending_feedback is not None:
                                status = "Feedback is already sending"
                                continue
                            if feedback_attempt is None or result.message != feedback_attempt[0]:
                                feedback_attempt = (result.message, uuid4())
                            from . import share_check

                            feedback = require_feature(Feature.FEEDBACK)
                            pending_feedback = submit_waking(
                                feedback.submit, *feedback_attempt, share_check.as_typed(Path(workspace or Path.cwd())))
                            status = "Sending feedback…"
                            draft, caret, operation = "", 0, uuid4().hex
                            input_history.reset()
                            restored_input = None
                            continue
                        if isinstance(result, cmds.WorkflowInspection):
                            last_workflow_inspection = result.text
                        if result is cmds.Action.DETACH:
                            remember_command()
                            draft, caret = "", 0
                            operation = uuid4().hex
                            store_view()
                            surfaces.close_cleanly()
                            return None
                        if not isinstance(result, (cmds.Overlay, cmds.FollowLink)):
                            overlay, selected = "", 0
                        if isinstance(result, cmds.AgentUi):
                            agent_ui = result.policy.value
                        if result is cmds.Action.RELOAD or isinstance(result, cmds.AgentUi):
                            from .relaunch import reload_refusal

                            draft, caret = "", 0
                            if refused := reload_refusal(reload_program):
                                status = refused
                                continue
                            store_view()
                            return TerminalExit.RELOAD
                        if isinstance(result, cmds.FollowLink) and shown:
                            selected = (
                                shown["cause"]
                                if result.link is cmds.Link.CAUSE
                                else journal.research_link(shown, result.link.value)
                            )
                            detail_offset = 0
                        elif isinstance(result, (cmds.Overlay, cmds.Dock, cmds.StatusRow, cmds.View, cmds.Layout, cmds.Panel, cmds.SelectEvent, NotifyChange, cmds.AskFiles)):
                            status = apply_result(result)
                        elif result is cmds.Action.PICKER:
                            active_mode, status, outcome = _modes().open_picker(
                                command, client, submit_waking, workspace, profile, profile_revision, status
                            )
                            if getattr(client, "auto_allow", False) is True:
                                surfaces._approvals_dirty = True
                            if active_mode is not None:
                                trace, follow = False, True
                        elif result is cmds.Action.MANAGER:
                            if surfaces.approval_pending:
                                raise ValueError("Approval pending")
                            manager.open(client, manager_workspace, persistent=save is not discard_view)
                            trace, follow = False, True
                        elif result is cmds.Action.COMPACT:
                            overlay, detail_offset = slash_mod.compact(client, operation), 0
                        elif isinstance(result, cmds.Research):
                            research = require_feature(Feature.RESEARCH)
                            overlay, reviewed = research.terminal_handoff(
                                client, result.text, operation, reviewed
                            )
                            detail_offset = 0
                        elif isinstance(result, cmds.Cancel):
                            status = live.request_cancel(ui_jobs, client, result.turn, current_turn)
                        elif isinstance(result, cmds.Steer):
                            if draft_steering is None or draft_steering.operation != operation:
                                draft_steering = live.steering_draft(result.text, operation, current_turn)
                            store_view()
                            status = live.send_steering(client, draft_steering)
                            steering_operation = (draft_steering.turn, draft_steering.operation)
                            draft_steering = None
                        elif isinstance(result, cmds.Withdraw):
                            try:
                                withdrawn = type_ahead.withdraw(
                                    typed_ahead, parse_position(result.position), deliveries,
                                    submit_waking, client,
                                )
                                status = viewport.inspection.record_withdrawal(withdrawn)
                            except (NoTypeAhead, TypeAheadInFlight) as error:
                                status = _notice(error)
                            store_view()
                        elif isinstance(result, cmds.Failed):
                            from .composer_failed import FailedAction, act_on_oldest

                            acted = act_on_oldest(
                                deliveries, result.action,
                                steering_target(current_turn, journal.timeline),
                            )
                            status = acted.status
                            if acted.action is FailedAction.EDIT:
                                # Resending the unchanged text keeps the authored id, so an input
                                # the daemon already accepted deduplicates (`DraftRevision.RESEND`).
                                draft, caret = acted.entry.text, len(acted.entry.text)
                                operation, restored_input = acted.entry.identity, acted.entry
                                input_history.reset()
                                store_view()
                                continue
                            wake()
                        elif isinstance(result, cmds.FillDraft):
                            fill_draft(result)
                            continue
                        elif isinstance(result, cmds.OpenRun):
                            if run_switch is None:
                                from .run_switch import RunSwitch

                                run_switch = RunSwitch()
                            status = run_switch.request(ui_jobs, client, Client, result)
                        elif isinstance(result, cmds.Skills):
                            from .operator import operator

                            if skills_job is None:
                                from .skills_job import SkillsJob

                                skills_job = SkillsJob()
                            status = skills_job.request(
                                ui_jobs, operator, client, workspace, result, operation
                            )
                        elif pending is not None:
                            # Trial and operator commands wait for the pending background command.
                            status = "Waiting for the active turn…"
                            continue
                        elif result is cmds.Action.TRIAL:
                            campaign = require_feature(Feature.CAMPAIGN)
                            inputs = _terminal_commands().trial_inputs(trial_environ)
                            pending = submit_waking(
                                campaign.plan_candidate,
                                client, inputs.incumbent, inputs.baseline, inputs.profile,
                            )
                            status = "Comparing public evidence"
                        else:  # Operate, or a FollowLink with no event shown
                            from .operator import operator

                            answer, pending, submits_turn = _terminal_commands().execute(
                                result.text, client, workspace, operation, operator, submit_waking
                            )
                            if pending is None:
                                overlay, detail_offset = answer, 0
                            else:
                                status = terminal_chrome.WORKING
                            if submits_turn:
                                submitted_turn = operation
                except (OSError, ValueError, KeyError, EditionUnavailable, _no_failed_input_type()) as error:
                    from .terminal_agent_keys import message_refused

                    named = draft_steering is not None and live.is_open(draft_steering.turn)
                    status = message_refused(error, open_turn=named) or pending_draft_status(error)
                    if isinstance(error, SteerRefused):
                        commands.append(error.record(journal.cursor))  # qra27: one lasting line
                    if draft.lstrip().startswith("/") and _slash().records_failed_outcome(draft):
                        remember_command()
                        finish_picker({"outcome": _notice(error)})
                    continue
                if not slash_command:
                    ux.record_prompt(draft)
                if slash_command:
                    slash_mod = _slash()
                    remember_command()
                    if outcome:
                        commands[-1]["payload"]["outcome"] = outcome
                        status = ""
                    overlay_command = slash_mod.echo_command(draft)
                    if pending is not old_pending:
                        pending_command = slash_mod.public_command(draft)
                        pending_draft, pending_operation = draft, operation
                draft = ""
                input_history.reset()
                operation = uuid4().hex
                restored_input = None
                caret = 0
            elif isinstance(key, str):
                draft, caret, refusal = composer_insert(draft, caret, key)
                if refusal is not None:
                    status = refusal.message
        changed = (
            (draft, caret, selected, offset, follow, detail_offset, panels.group, research_pane.position()) != prior
            or len(commands) != command_count
            or paste_at_start is not None
        )
        if paste_origin is None and changed:
            if draft and draft != original_draft and not paste_aborted:
                if (
                    restored_input is not None
                    and restored_input.revision(draft) is DraftRevision.RESEND
                ):
                    operation = restored_input.identity
                else:
                    operation = uuid4().hex
            store_view()
