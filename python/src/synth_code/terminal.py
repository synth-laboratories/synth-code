"""Interactive conversation, history navigation and durable composer state."""

from __future__ import annotations

import curses
import logging
import sys
import time
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from uuid import uuid4

from . import (
    approvals,
    context_panel,
    permission_mode,
    slash,
    terminal_commands,
    terminal_layout,
    terminal_modes,
    terminal_research,
    terminal_ux,
)
from .agent_panels import agent_panels
from .client import Client, Rejected
from .commands import (
    Action,
    AgentUi,
    Cancel,
    Dock,
    Failed,
    Feedback,
    FollowLink,
    Layout,
    Link,
    OpenRun,
    Overlay,
    Panel,
    Research,
    SelectEvent,
    Skills,
    StatusRow,
    Steer,
    SwitchRun,
    View,
    Withdraw,
    WorkflowInspection,
)
from .composer_delivery import ComposerDelivery, DraftRevision
from .composer_failed import FailedAction, NoFailedInput, act_on_oldest, failed_hint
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
    APPROVAL_KEYS,
    EXIT_CONFIRM_HINT,
    ApprovalGrace,
    ExitConfirm,
    InputOwner,
    InputStack,
)
from .job_control import JobControlRefused, refusal_record, stop_job
from .job_tray import refuse_outlived_stop
from .job_tray import job_rows, project_tray
from .live_turns import LiveTurns, SteeringDraft, SteerRefused, submit, wake_after
from .mention_completion import WorkspacePaths, mention_choices
from .model_picker import ModelPicker, ServiceTierPicker
from .notify import NotifyChange
from .operator import operator
from .panel_request import HillclimbMonitorStrip, panel_requests, visible_monitor
from .paste_blob import DraftBlobs, PasteBuffer, pending_draft_status, upload_blob
from .permission_mode import PermissionMode
from .rex_panel_count import RexPanelCount
from .run_switch import RunSwitch
from .skills_job import SkillsJob
from .terminal_automations import ControlRefusal, automation_panel_names, control_error_code, control_refusal
from .terminal_clipboard import Clipboard, TranscriptSelection
from .terminal_footer import Footer, FooterAccounting, accounting_enabled
from .terminal_journal import JOURNAL_ERRORS, TerminalJournal
from .terminal_manager import ManagerComposer
from .terminal_modes import Accounts, Permissions, UiMode
from .terminal_surfaces import TerminalExit, TerminalSurfaces
from .terminal_viewport import TerminalViewport
from .turn_phase import steering_target
from .turn_status import TurnStatusKind, turn_status
from .type_ahead import (
    NoTypeAhead,
    TypeAhead,
    TypeAheadInFlight,
    parse_position,
    type_ahead_rows,
)
from .ui_worker import UiWorker
from .view import (
    InputDecoder,
    InputEventKind,
    InputHistory,
    TerminalInput,
    apply_composer_edit,
    composer_insert,
    composer_line_move,
    composer_paste,
    decode_batch,
    discard_view,
    is_composer_text,
)

__all__ = ["terminal"]

# Side-agent detail: ←/→ move the newer playbook revision of the diff, Shift+←/→ the older.
_REVISION_KEYS = {
    curses.KEY_LEFT: (-1, False),
    curses.KEY_RIGHT: (1, False),
    curses.KEY_SLEFT: (-1, True),
    curses.KEY_SRIGHT: (1, True),
}


def _approval_notice(queue, turn, status):
    """The timed footer already identifies a single pending decision for this turn."""
    if (
        status.kind is TurnStatusKind.AWAITING_APPROVAL
        and queue.deciding is None
        and len(queue.cards) == 1
        and queue.focused.source_turn == turn
        and queue.focused.phase == "proposed"
        and queue.focused.fault is None
    ):
        return ""
    return queue.status


def _update_automation_drawer(panels, journal, projection, previous):
    """Invalidate painted drawer content when its rows or details change."""
    panels.set_automations(projection)
    # Observation time advances even when every painted value is unchanged.
    key = projection.rows, projection.details_by_id
    if key != previous:
        journal.live_revision += 1
    return key


def _dispatch_automation_control(controller, client, automation_id: str, action, refresh) -> ControlRefusal | None:
    if controller is None:
        return ControlRefusal(code="store_unavailable", text="Automations store unavailable")
    from .companion.bridge_stream import BridgeProtocolError

    owner_client = client if client.viewer is None else None
    action_name = action.value if hasattr(action, "value") else str(action)
    try:
        controller.perform_action(
            automation_id,
            action_name,
            owner_run=owner_client.run if owner_client is not None else None,
            owner_client=owner_client,
        )
    except (BridgeProtocolError, OSError, Rejected) as error:
        # Every refused owner control leaves a trace in the terminal's diagnostics log (qjd39: a
        # client-side refusal reached no journal and named no code). The runtime journals its own
        # refusals as `monitor.control.refused`.
        refusal = control_refusal(action, error)
        logging.getLogger(__name__).warning(
            "owner control refused: action=%s automation=%s code=%s error=%s: %s",
            action_name, automation_id, refusal.code, type(error).__name__, error,
        )
        return refusal
    refresh()
    return None


def terminal(
    screen, client, saved, save, workspace=None, *,
    prompt=None, development=False, after_first_paint=None,
    trial_environ: Mapping[str, str], rex_server: str | None = None,
):
    inp = TerminalInput(sys.stdin.fileno())
    if client.viewer is None:
        client.terminal_policy = saved.get("agent_ui", "on")
    try:
        with panel_requests(client) as take_panel_request:
            if (fd := take_panel_request.wake_fd) is not None:
                inp.external_wake = (fd,)
            return _terminal(
                screen, client, saved, save, workspace, take_panel_request, inp, prompt,
                terminal_layout.header_version(development=development), after_first_paint,
                trial_environ=trial_environ, rex_server=rex_server,
            )
    finally:
        client.terminal_policy = None
        inp.close()


def _terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, after_first_paint=None, *, clipboard_factory=Clipboard,
    trial_environ: Mapping[str, str] = terminal_commands.NO_TRIAL_INPUTS,
    rex_server: str | None = None,
):
    from .companion.temper_follow import follow_owner_temper

    wake = inp.wake
    with (
        client.subscribe(wake=wake, with_history=True) as subscription,
        follow_owner_temper(client, workspace, wake=wake),
    ):
        return _run_terminal(
            screen, client, saved, save, workspace, take_panel_request, inp, prompt,
            version_label, subscription, wake, after_first_paint,
            clipboard_factory=clipboard_factory, trial_environ=trial_environ, rex_server=rex_server,
        )


def _run_terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, subscription, wake, after_first_paint=None, *,
    clipboard_factory=Clipboard, trial_environ: Mapping[str, str], rex_server: str | None = None,
):
    def submit_waking(*args, **kwargs):
        return wake_after(submit(*args, **kwargs), wake)

    transcript_painted = False
    footer_accounting = FooterAccounting()
    rex_panels = RexPanelCount() if client.viewer is None else None
    preview_worker = PreviewWorker(submit_waking)
    deliveries = ComposerDelivery(saved.get("pending_inputs", []), submit_waking)
    manager = ManagerComposer(
        client.run, saved.get("manager_composer") if client.viewer is None else None,
    )
    manager_workspace = Path(workspace) if workspace else None
    ui_jobs = UiWorker(submit_waking)
    clipboard = clipboard_factory(ui_jobs)
    run_switch = RunSwitch()
    skills_job = SkillsJob()
    failed_seen = len(deliveries.failed)
    checked_receipts = None
    decision_receipt: approvals.DecisionReceipt | None = None
    type_ahead = TypeAhead()
    retry_shown = ""
    tray_selection = None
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
    seen_rows = terminal_layout.SeenRows()  # so `↓ N new` counts only rows never shown
    commands = saved.get("commands", [])
    overlay_command = pending_command = ""
    trace = saved.get("trace", False)
    styles = terminal_layout.palette()
    decoder = InputDecoder()
    approval_grace = ApprovalGrace(time.monotonic)
    exit_confirm = ExitConfirm(time.monotonic)
    ux = terminal_ux.TerminalUx(
        saved, screen, history_file=history_path(client.state, workspace) if workspace else None,
        journal_prompts=lambda: input_history.entries,
        blobs=DraftBlobs(client),
    )
    panels = agent_panels(saved.get("seen_findings", {}), client.edition)
    terminal_research.register_research_keys()
    research_pane = terminal_research.ResearchPane(Path(workspace) if workspace else None)
    journal = TerminalJournal(client, input_history, live, panels, subscription)
    temper_controller = None
    temper_error_types: tuple[type[BaseException], ...] = (OSError,)
    last_automations_key = None
    if workspace:
        try:
            from .companion.temper_bridge import (
                TemperBridgeError,
                TemperSessionController,
                workspace_temper_store_path,
            )

            temper_error_types = (TemperBridgeError, OSError)
            temper_controller = TemperSessionController(
                store_path=workspace_temper_store_path(Path(workspace))
            )
        except (ImportError, OSError, ValueError):
            temper_controller = None

    def refresh_automations() -> None:
        nonlocal last_automations_key
        if temper_controller is None:
            return
        try:
            proj = temper_controller.projection()
        except temper_error_types as error:
            # The drawer keeps its last rows, but a store it cannot read refuses every control:
            # say why in the diagnostics log (qjd39).
            logging.getLogger(__name__).warning(
                "automations store unreadable: code=%s error=%s: %s",
                control_error_code(error), type(error).__name__, error,
            )
            return
        last_automations_key = _update_automation_drawer(panels, journal, proj, last_automations_key)

    refresh_automations()
    # The run's subagents pack switch, from the active profile the runtime journals (SYN-6299).
    def pack() -> SubagentsPack:
        return SubagentsPack.of(journal.profile)

    surfaces = TerminalSurfaces(
        client, wake, workspace=Path(workspace) if workspace else None, worker=ui_jobs,
        subagents_pack=pack, rex_server=rex_server,
    )
    hillclimb_monitors = HillclimbMonitorStrip()
    viewport = TerminalViewport(journal, commands, surfaces)
    workspace_paths = WorkspacePaths(Path(workspace) if workspace else None)

    def composer_choices(text):
        """Slash commands for ``/…``, workspace paths for a trailing ``@…`` (SYN-6455)."""
        return slash.completions(text, client.edition, pack()) or mention_choices(text, workspace_paths)
    selection = TranscriptSelection()
    status = saved.get("view_warning", "") or ux.warning
    offset = saved.get("offset", 0)
    follow = saved.get("follow", True)
    draft = saved.get("draft", "")
    caret = min(len(draft), saved.get("caret", len(draft)))
    selected = saved.get("event", 0)
    detail_offset = saved.get("detail_offset", 0)
    overlay = ""
    companion_monitor = None
    last_workflow_inspection = ""
    # `/context` rows docked above the composer; the transcript stays in view (`Dock`).
    dock: Dock | None = None
    tool_overlay = False
    saved_operation = saved.get("operation")
    operation = saved_operation or uuid4().hex
    draft_steering = SteeringDraft.restore(saved.get("draft_steering"), operation) if draft else None
    # The undelivered input last put back into the draft; while the draft still holds its
    # exact text, sending it reuses the input's id (`DraftRevision.RESEND`).
    restored_input = None
    pending = None
    pending_feedback = None
    feedback_attempt = None
    active_mode: UiMode = None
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
        payload = {"summary": slash.public_command(draft), "operation": operation}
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
        retain_draft = slash.retain_draft(draft)
        save(
            {
                "commands": commands,
                "pending_inputs": deliveries.snapshot(),
                "manager_composer": manager.snapshot() if manager.has_state else None,
                "seen_findings": panels.seen,
                "agent_ui": agent_ui,
                "notify": ux.notifier.mode.value,
                "draft": draft if retain_draft else "",
                "caret": caret if retain_draft else 0,
                "event": selected,
                "trace": trace,
                "offset": offset,
                "follow": follow,
                "detail_offset": detail_offset,
                "operation": operation,
                "draft_steering": draft_steering.to_dict() if (
                    retain_draft and draft and draft_steering is not None
                    and draft_steering.operation == operation
                ) else None,
            }
        )

    def finish_picker(result):
        commands[-1]["payload"].update(result)
        viewport.invalidate()
        store_view()

    def apply_result(result):
        """Apply a registry command's typed result to the view; returns the status row."""
        nonlocal overlay, selected, detail_offset, trace, follow, dock
        if isinstance(result, Dock):
            dock = result
            return ""
        nonlocal companion_monitor
        if isinstance(result, Overlay):
            if companion_monitor is not None:
                companion_monitor.hide()
            companion_monitor = getattr(result, "monitor", None)
            overlay, selected, detail_offset = result.text, 0, 0
            return ""
        if isinstance(result, StatusRow):
            return result.text
        if isinstance(result, Layout):
            surfaces.command(result.action)
            return ""
        if isinstance(result, Panel):
            group = result.group.value
            if not result.close:
                panels.open(group)
            elif panels.group == group:
                panels.open(None)
            return ""
        if isinstance(result, SelectEvent):
            if not 1 <= result.seq <= cursor:
                raise ValueError(f"No event {result.seq} in this run (latest is {cursor})")
            overlay, selected, detail_offset = "", result.seq, 0
            return status
        if isinstance(result, NotifyChange):
            status_line = ux.set_notify(result)
            store_view()
            return status_line
        if result is View.SIDEBAR:
            panels.open(None if panels.group == "side" else "side")
        elif result is View.TRACE:
            trace, follow, overlay, selected = True, True, "", 0
        elif result is View.BACK:
            trace, follow, overlay, selected = False, True, "", 0
            panels.open(None)
        return status

    glyph_preview = surfaces.glyph_preview

    def input_stack():
        """This key's owners, innermost first (SYN-6439)."""
        focused = surfaces.approvals.focused if surfaces.approvals.cards else None
        return InputStack.of({
            InputOwner.SELECTION: bool(selection.rows),
            InputOwner.TOOL_DETAIL: surfaces.tool_follow.selected is not None,
            InputOwner.JOB_FOLLOW: followed_job is not None or overlay_command == "Job",
            InputOwner.TRAY: tray_selection is not None or stop_candidate is not None,
            InputOwner.GROUP_FOCUS: surfaces.group_focus is not None,
            InputOwner.PICKER: active_mode is not None,
            InputOwner.COMPLETIONS: bool(choices) and not dismissed,
            InputOwner.GLYPH_PREVIEW: bool(glyph_preview.opened or glyph_preview.focus),
            InputOwner.OVERLAY: bool(overlay) and not tool_overlay and overlay_command != "Job",
            InputOwner.DOCK: dock is not None,
            InputOwner.APPROVAL: (
                not draft and focused is not None and inline_visible
                and shown_card == (focused.effect, focused.digest)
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
            active_mode = terminal_modes.back(active_mode, finish_picker, cancel=interrupt)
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
            status = failed_hint(deliveries)
        elif error_status and not deliveries.failed:
            # Not failed, so the delivery status is its retry count; remember the
            # exact value shown so it clears once the retry settles.
            status = retry_shown = error_status
        elif retry_shown and status == retry_shown:
            status = retry_shown = ""
        failed_seen = len(deliveries.failed)
        if (cancel_status := live.drain_cancels()) is not None:
            status = cancel_status
        if (copy_status := clipboard.drain()) is not None:
            status = copy_status
        if withdraw_status := type_ahead.poll():
            status = withdraw_status
        if isinstance(switched := run_switch.drain(), SwitchRun):
            store_view()
            return switched.run
        if switched is not None:
            status = switched
        if (skills_answer := skills_job.drain()) is not None:
            status = apply_result(skills_answer)
        if changed:
            store_view()
        if pending is not None and pending.done():
            if not pending.cancelled() and isinstance(refusal := pending.exception(), JobControlRefused):
                # One lasting transcript line per refusal; the status line also shows it.
                commands.append(refusal_record(refusal, journal.cursor))
            result_overlay, status = terminal_commands.command_result(client, pending, pending_command)
            if result_overlay is not None:
                overlay, overlay_command, detail_offset = result_overlay, pending_command, 0
            pending = None
            pending_command = ""
        if pending_feedback is not None and pending_feedback.done():
            feedback = require_feature(Feature.FEEDBACK)
            try:
                receipt = pending_feedback.result()
            except feedback.FeedbackError as error:
                status = str(error)
                if not error.uncertain:
                    feedback_attempt = None
            except Exception as error:  # noqa: BLE001 -- Keep the composer usable on a worker failure.
                status = f"Feedback failed: {error}"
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
        if win_size is not None and win_size != screen.getmaxyx():
            curses.resize_term(win_size[0], win_size[1])
            force_redraw = True
        height, width = screen.getmaxyx()
        if take_panel_request():
            research_pane.close()
            panels.open("side")
        status, journal_status = journal.update(status, steering_operation, surfaces.observe)
        previous_manager_status = manager.status
        if manager.observe_profile(journal.profile_revision) and status == previous_manager_status:
            status = manager.status
        if manager.observe_accepted(journal.timeline):
            # Core recorded this draft as sent, from here or another client (qua3).
            store_view()
            if status in (previous_manager_status, "Manager draft retained"):
                status = manager.status
        if share_manager and manager.sync_draft(client.state):
            store_view()
        journal.refresh_activity(submit_waking)
        if deliveries.failed:
            receipts = (journal.cursor, len(journal.timeline), tuple(deliveries.failed))
            if receipts != checked_receipts:
                checked_receipts = receipts
                old_hint = failed_hint(deliveries)
                if deliveries.reconcile_admissions(journal.timeline):
                    if status == old_hint:
                        status = failed_hint(deliveries)
                    failed_seen = len(deliveries.failed)
                    store_view()
        else:
            checked_receipts = None
        surfaces.update()
        if surfaces.approval_pending and manager.yield_to_approval():
            store_view()
        refresh_automations()
        if (decided := surfaces.take_decision_message()) is not None:
            # One-off successful approvals remain available in expanded tool history.
            status = "" if approvals.is_one_off_approval_notice(decided) else decided
            decision_receipt = approvals.DecisionReceipt(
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
        hillclimb_on = bool(
            (isinstance(journal.profile, Mapping) and "hillclimb" in (journal.profile.get("plugins") or ()))
            or any(getattr(m, "pack", "") == "hillclimb" for m in getattr(surfaces.host.layout, "mounts", ()))
        )
        research_pane.set_hillclimb_enabled(hillclimb_on)
        if research_pane.poll(submit_waking, time.monotonic()):
            journal.live_revision += 1
        panel_open = panels.group is not None or research_pane.is_open
        shown_draft = manager.text if manager.active else draft
        shown_caret = manager.caret if manager.active else caret
        panes = terminal_layout.geometry(
            height, width, panel_open, mounted=surfaces.side,
            draft=shown_draft, caret=shown_caret, state=client.state, preview_worker=preview_worker,
        )
        content_width, view = panes.core_width, panes.capacity
        disclosure_row = research_pane.composer_disclosure_row(
            content_width,
            automations_summary=panels.automation_summary(),
            automations_open=panels.group == "automations",
        )
        view = max(1, view - int(disclosure_row is not None))
        retained_jobs = job_rows(surfaces.host.sources)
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
        tray, tray_selection, stop_candidate, painted_stop = project_tray(
            jobs, job_ids, tray_selection, stop_candidate, client, view, content_width,
            blocked=surfaces.approval_pending, stop_row=stop_row,
        )
        view -= len(tray)
        cursor, profile, profile_revision = journal.cursor, journal.profile, journal.profile_revision
        shown_monitor = visible_monitor(client, journal.workflow)
        if journal.workflow is None:
            shown_monitor = hillclimb_monitors.update(client, cursor, surfaces.host.layout.mounts)
        view = max(1, view - bool(shown_monitor))
        current_turn = live.current(submitted_turn)
        typed_ahead = type_ahead.entries(
            deliveries, live.queued_inputs, current_turn, journal.timeline,
            live.queued_steer_targets,
        )
        typed_rows = type_ahead_rows(typed_ahead)
        view = max(1, view - len(typed_rows))
        docked = (
            context_panel.fit_below_transcript(dock.render(content_width), view - context_panel.TRANSCRIPT_ROWS_MIN)
            if dock is not None else []
        )
        view = max(1, view - len(docked))
        agent_binding, side_binding = journal.model_bindings({})
        side_models = journal.side_model_bindings()
        if completion_draft != draft:
            completion_draft, completion_index, dismissed = draft, 0, False
        choices = (
            composer_choices(draft)
            if not dismissed
            and not manager.active
            and active_mode is None
            and not panels.focused
            and not research_pane.focused
            else []
        )
        picker, active_mode, status = terminal_modes.rows(
            active_mode, client, profile, content_width, finish_picker, status
        )
        focused_card = surfaces.approvals.focused
        active_approval = (
            focused_card.effect
            if focused_card is not None and not (overlay or shown or choices or picker or panes.side_only)
            else None
        )
        offset = viewport.update(
            panes, view, offset, follow=follow, trace=trace, side_models=side_models,
            active_approval=active_approval,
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
            or paste_buffer is not None or surfaces.agent_ui.pending is not None or agent_ui == "off"
        )
        glyph_preview.reconcile(permitted=glyph_permitted)
        mounted_side, mounted_inline, agent_prompt, shown_card = surfaces.compose_frame(
            width, panes, view, legacy=panel_open, protected=not ui_clear,
            inspecting=bool(overlay or shown or choices or picker or panes.side_only),
            allow_agent=ui_clear and agent_ui != "off" and glyph_preview.opened is None,
            stop_pending=stop_candidate is not None, timeline=journal.timeline,
            current_turn=current_turn, live=live, draft_active=bool(draft),
        )
        if glyph_permitted and surfaces.host.focus is None and tray_selection is None and surfaces.group_focus is None:
            mounted_side = glyph_preview.decorate(mounted_side)
            mounted_inline = glyph_preview.decorate(mounted_inline)
        status_free = terminal_layout.status_row_free(
            shaded="user-turn" in styles,
            working=current_turn is not None and current_turn in live.active,
            recipient=manager.active or manager.has_state or not follow,
            workflow=bool(shown_monitor),
            inline=bool(mounted_inline),
        )
        view = max(1, view - len(mounted_inline)) + terminal_layout.IDLE_STATUS_ROWS * status_free
        panels.offset = min(panels.offset, max(0, len(side) - view))
        end_offset = max(0, len(projected) - view)
        offset = terminal_layout.follow_window(len(projected), view, offset, follow=follow).offset
        if ui_clear and agent_ui != "off":
            agent_row = surfaces.agent_ui.position(viewport)
            if agent_row is not None:
                follow, offset = False, min(agent_row, end_offset)
        tool_selection_permitted = not (
            draft or shown or overlay or panel_open or active_mode is not None or surfaces.approval_pending
        )
        if companion_monitor is not None:
            if overlay == companion_monitor.text:
                overlay = companion_monitor.render(content_width, view)
                overlay_command = ""
            else:
                companion_monitor.hide()
                companion_monitor = None
        visible = viewport.visible_transcript(
            overlay=overlay, shown=shown, overlay_command=overlay_command, detail_offset=detail_offset,
            offset=offset, capacity=view, width=content_width, panel_open=panel_open,
            tool_selection_permitted=tool_selection_permitted,
        )
        body, visible_groups, visible_tools = visible.rows, visible.groups, visible.tools
        detail_offset = visible.detail_offset
        mode = "Event detail · /back" if shown else "Journal · /back" if trace else ""
        if glyph_preview.opened:
            body = glyph_preview.rows(view, content_width)
            visible_groups, visible_tools = {}, {}
        selection_frame = (offset, content_width)
        selectable = not (
            panes.side_only or overlay or shown or trace or panel_open or
            surfaces.approval_pending or active_mode is not None or picker or choices or draft
            or glyph_preview.opened or manager.active
        )
        if selectable:
            selection.paint(body, selection_frame)
        else:
            selection.clear()
        waiting_label = surfaces.approvals.waiting_label(current_turn) if current_turn else ""
        applying_decision = bool(current_turn and surfaces.approvals.applying_decision(current_turn))
        frame_now = time.time()
        window = terminal_layout.follow_window(len(projected), view, offset, follow=follow)
        seen_rows.observe(window, len(projected), journal.cursor)
        if inp.window_size() not in (None, (height, width)):
            # The terminal resized while this frame was being composed. Painting it
            # would lay out the old geometry on the new screen (a torn frame), so
            # compose again at the new size instead.
            continue
        read_accounting = transcript_painted and accounting_enabled(
            client.viewer, profile, journal_status,
        )
        accounting = footer_accounting.update(submit_waking, time.monotonic(), read_accounting)
        local_panels = surfaces.panel_tray(submit_waking, frame_now)
        local_panel_labels = surfaces.measurement_panel_labels(local_panels)
        # Names stay once seen: a closed and reopened panel keeps its name, not its id (qha39).
        panels.automations.panel_names = {
            **panels.automations.panel_names, **automation_panel_names(local_panels, local_panel_labels)}
        footer = Footer.project(
            profile, journal.models, live.active.get(current_turn), workspace, accounting,
            status=turn_status(
                live, current_turn, journal.timeline,
                awaiting_approval=bool(waiting_label), applying_decision=applying_decision,
                connection=journal.connection,
                delivery_gaps=journal.delivery_gaps,
                pending_approvals=surfaces.approvals.undecided,
                approval_since=surfaces.approvals.undecided_since(),
            ),
            now=frame_now,
            rex_panels=rex_panels.update(client, submit_waking, time.monotonic()) if rex_panels else None,
            panel_surfaces=local_panels,
            panel_labels=local_panel_labels,
            mounted_panels=len(surfaces.host.mount_ids),
            hidden_panels=len(surfaces.frame.hidden) if surfaces.frame is not None else 0,
            panel_jobs=retained_jobs,
            stale_panel_sources=frozenset(
                identity for identity, source in surfaces.host.sources.items()
                if source.pack.manifest.id == "jobs" and source.health.value == "stale"
            ),
            service_tiers=journal.service_tiers,
            model_picker=getattr(client, "model_ui_picker", None),
            rate_limits=getattr(client, "rate_limit_tracker", None),
        )
        if research_pane.is_open:
            research_rows = research_pane.rows(panes.side_width)
            research_pane.offset = min(research_pane.offset, max(0, len(research_rows) - view))
        else:
            research_rows = ()
        inline_visible = terminal_layout.draw(
            screen,
            styles,
            version_label=version_label,
            reattached=bool(saved_operation),
            agent_binding=agent_binding,
            active_core_model=live.core_model_label(),
            side_binding=side_binding,
            status=(
                _approval_notice(surfaces.approvals, current_turn, footer.status) or journal_status
                or (manager.status if manager.active else status)
                or surfaces.status or str(surfaces.approvals_unavailable or "") or failed_hint(deliveries)
            ),
            draft=shown_draft,
            body=body,
            mode=mode,
            hidden_badge=surfaces.hidden_badge,
            panes=panes,
            side=research_rows if research_pane.is_open else (side if panels.group else mounted_side),
            side_offset=research_pane.offset if research_pane.is_open else (panels.offset if panels.group else 0),
            roster=panels.roster_rows(panes.side_width, side_models)
            if panes.side_start is not None and not panel_open and ui_clear else (),
            panel_title=research_pane.title(width=panes.side_width) if research_pane.is_open else (panels.title(width=panes.side_width) if panels.group else "Views"),
            mounted_inline=mounted_inline,

            panel_group="research" if research_pane.is_open else panels.group,
            subagents=panels.subagent_summary(),
            summary=(
                "" if journal.history_at is None
                else terminal_layout.side_footer_summary(panels.side_summary(), client.edition, pack())
            ),
            picker=picker,
            workflow=shown_monitor,
            recipient=(
                manager.label if manager.active
                else seen_rows.indicator(window, journal.cursor) or ("To Core" if manager.has_state else "")
            ),
            tray=tray, type_ahead=typed_rows, dock=docked, footer=footer,
            status_free=status_free,
            choices=choices,
            completion_index=completion_index,
            cache=frame_cache,
            force=force_redraw,
            rex_tools=surfaces.rex_tools,
            visible_tools=visible_tools,
            disclosure_row=disclosure_row,
        )
        if companion_monitor is not None:
            companion_monitor.flush(body if not panes.side_only and not picker else ())
        glyph_preview.observe_paint([
            *(mounted_side[:panes.capacity] if panes.side_start is not None and not panels.group else ()),
            *(mounted_inline if inline_visible else ()),
        ] if glyph_permitted else ())
        if inline_visible:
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
        force_redraw = False
        now = time.monotonic()
        deadlines = (
            decoder.timeout_ms(now), deliveries.timeout_ms(now),
            1000 if companion_monitor is not None else None,
            footer_accounting.wait_ms(now, read_accounting),
            rex_panels.wait_ms(now) if rex_panels else None,
            research_pane.wait_ms(now),
            1000 if tray and any(job.started_at_ns is not None for job in jobs) else None,
            surfaces.live_timeout_ms(now),
            footer.status.next_tick_ms(footer.now),
        )
        wait_ms = min((timeout for timeout in deadlines if timeout is not None), default=None)
        did_resize = inp.poll(0 if viewport.rewrapping else wait_ms)
        prior = (draft, caret, selected, offset, follow, detail_offset, panels.group)
        command_count = len(commands)
        paste_at_start = paste_origin
        paste_aborted = False
        decoded = [(InputEventKind.RESIZE, 0)] if did_resize else []
        if inp.buf:
            decoded.extend(decode_batch(inp, decoder, time.monotonic))
        elif timed_out := decoder.on_timeout(time.monotonic()):
            decoded.append((timed_out, 0))
        for kind, stroke in decoded:
            if kind is InputEventKind.EOF:
                if paste_origin is not None:
                    draft, caret, operation = paste_origin
                store_view()
                return None
            if kind is InputEventKind.RESIZE:
                sz = inp.window_size()
                if sz is not None:
                    curses.resize_term(sz[0], sz[1])
                else:
                    curses.update_lines_cols()
                force_redraw = True
                shown_card = painted_stop = agent_prompt = None
                glyph_preview.observe_paint(())
                continue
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
                    terminal_layout.move_panel(panels, side, view, step)
                elif shown or overlay:
                    detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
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
                        status = f"Cancel turn {current_turn} · {error}"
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
                    status = "Ctrl+C clears the draft"
                elif target is InputOwner.COMPOSER:
                    status = "Ctrl+D or /exit detaches"
                else:
                    close_owner(target)
                continue
            if glyph_preview.navigate(
                kind, stroke, permitted=(
                    glyph_permitted and not draft and not selection.rows
                    and tray_selection is None and surfaces.group_focus is None
                    and surfaces.host.focus is None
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
                    status = str(error)
                else:
                    store_view()
                continue
            if isinstance(active_mode, Permissions):
                active_mode, status = terminal_modes.permission_key(
                    active_mode, key, client, profile, profile_revision, status, ui_jobs
                )
                continue
            if research_pane.is_typing_query() and active_mode is None:
                outcome = research_pane.handle_key(key)
                if outcome.notice:
                    status = outcome.notice
                continue
            if completion_draft != draft:
                completion_draft, completion_index, dismissed = draft, 0, False
                choices = (
                    composer_choices(draft)
                    if active_mode is None and not panels.focused
                    else []
                )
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
                store_view()
                return TerminalExit.RELOAD
            if isinstance(active_mode, (ModelPicker, ServiceTierPicker)):
                active_mode, status = terminal_modes.model_key(active_mode, key, finish_picker, status)
                continue
            if isinstance(active_mode, terminal_modes.Mcp):
                active_mode, status, replacement = terminal_modes.mcp_key(active_mode, key, finish_picker, status)
                if replacement is not None:
                    draft, caret = replacement, len(replacement)
                continue
            if isinstance(active_mode, Accounts):
                active_mode, status, replacement = terminal_modes.account_key(
                    active_mode, key, client, profile, profile_revision, finish_picker, status, ui_jobs
                )
                if replacement is not None:
                    draft, caret = replacement, len(replacement)
                continue
            # The card owns a/d/v only while it is painted, focused and innermost with an
            # empty draft, and only after its grace; otherwise the letter is typed (or held
            # while a card is pending).
            if (
                input_stack().owns_approval_key(stroke)
                and approval_grace.settled(shown_card)
                and (message := surfaces.approval_key(stroke, painted=shown_card, input_kind=kind)) is not None
            ):
                status = message
                shown_card = None
                continue
            if not draft and stroke in APPROVAL_KEYS and surfaces.approvals.cards:
                continue
            if (tool_selection_permitted and not tray_selection
                    and surfaces.select_tool(key, visible_tools, journal=journal)):
                detail_offset = 0
                continue
            if (
                not draft and key in ("y", "n") and inline_visible and agent_prompt is not None
                and agent_prompt == surfaces.agent_ui.revision
            ):
                surfaces.agent_command("accept" if key == "y" else "reject")
                agent_prompt = None
                continue
            if not (draft or overlay or shown or panels.group or surfaces.approval_pending) and (
                stop_candidate is not None or (tray and job_ids)
            ):
                selected_job = jobs[job_ids.index(tray_selection)] if tray_selection in job_ids else None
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
                        elif not (stop_candidate == painted_stop == tray_selection and can_stop_job):
                            status = "The selected job is no longer available to stop"
                        elif pending is None:
                            pending = submit_waking(stop_job, client, selected_job)
                            pending_command = "Stop job"
                    stop_candidate = None
                    continue
                if key == "x" and selected_job is not None:
                    if can_stop_job:
                        stop_candidate, stop_row = tray_selection, selected_job
                    else:
                        status = "Job source is read-only"
                    continue
                if key == curses.KEY_DOWN or (tray_selection is not None and key == curses.KEY_UP):
                    index = job_ids.index(tray_selection) if tray_selection in job_ids else -1
                    tray_selection = job_ids[(index + (1 if key == curses.KEY_DOWN else -1)) % len(jobs)]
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
                modes = slash.permission_modes(client.edition)
                held = permission_mode.current(profile)
                if held is not PermissionMode.YOLO and PermissionMode.YOLO in modes:
                    active_mode = Permissions(modes.index(PermissionMode.YOLO))
                    status = "Enter enables YOLO · Esc keeps Manual"
                    continue
                mode = PermissionMode.MANUAL if held is PermissionMode.YOLO else PermissionMode.YOLO
                try:
                    status = slash.permissions(client, profile, profile_revision, mode)
                except (ValueError, OSError) as error:
                    status = str(error)
                continue
            if research_pane.is_open and key == 9 and not choices:
                research_pane.focused = not research_pane.focused
                continue
            if research_pane.is_open and research_pane.focused and not choices:
                if key == curses.KEY_F5:
                    research_pane.close()
                    continue
                outcome = research_pane.handle_key(key)
                if outcome.handled:
                    if outcome.notice:
                        status = outcome.notice
                    continue
                if isinstance(key, str) or apply_composer_edit(draft, caret, key)[2]:
                    research_pane.focused = False
            if panels.group and key == 9 and not choices:
                panels.focused = not panels.focused
                continue
            if (
                panels.focused
                and panels.group == "automations"
                and not choices
                and key in ("p", "r", "R", "x", "d", curses.KEY_DC)
            ):
                control_error: ControlRefusal | None = None

                def _on_control(automation_id: str, action) -> None:
                    nonlocal control_error
                    control_error = _dispatch_automation_control(
                        temper_controller, client, automation_id, action, refresh_automations,
                    )

                outcome = panels.handle_automation_key(key, on_control=_on_control)
                if outcome is not None and outcome.handled:
                    journal.live_revision += 1
                    if control_error is not None:
                        status = control_error.text
                    elif not outcome.allowed and outcome.refusal_reason:
                        status = outcome.refusal_reason
                    elif outcome.allowed and outcome.notice:
                        status = outcome.notice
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
                    draft, consumed, hint = terminal_modes.complete(draft, key, choices[completion_index])
                    caret = len(draft)
                    if consumed:
                        completion_draft, dismissed = draft, True
                        status = hint or status
                        continue
            if curses.KEY_F5 == key:
                if research_pane.toggle_open():
                    panels.open(None)
                continue
            if curses.KEY_F4 == key:
                research_pane.close()
                refresh_automations()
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
                terminal_layout.move_panel(panels, side, view, step)
            elif panels.focused and not choices and key in (10, 13):
                panels.enter()
                if (agent := panels.playbook_agent()) is not None:
                    try:
                        panels.load_playbook(client.playbook(agent))
                    except (OSError, ValueError) as error:
                        status = f"Playbook {agent}: {error}"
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
                terminal_layout.move_panel(panels, side, view, direction * view)
            elif key == 4:
                surfaces.close_cleanly()
                return None
            elif (edited := ux.composer_key(key, draft)) is not None:
                if edited.draft != draft:
                    draft, caret, operation = edited.draft, len(edited.draft), uuid4().hex
                status = edited.status_line
                if edited.editor_ran:
                    surfaces.refresh_resume()
            elif (shown or overlay) and key in (curses.KEY_DOWN, curses.KEY_UP):
                step = 1 if key == curses.KEY_DOWN else -1
                detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                direction = -1 if key == curses.KEY_UP else 1
                # A multi-line draft moves between its lines before recalling history.
                caret, moved = composer_line_move(draft, caret, direction)
                if not moved and (recalled := input_history.move(direction, draft, caret)):
                    if (parts := input_history.recalled_parts()) is None:
                        draft, caret = recalled
                        operation = uuid4().hex
                    else:
                        change = ux.recall(parts, draft)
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
            elif key in (10, 13) and draft.strip():
                original_draft = paste_at_start[0] if paste_at_start is not None else prior[0]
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
                        command = slash.resolve(draft, client.edition, pack())
                        result = slash.dispatch(command, client)
                        if isinstance(result, Feedback):
                            if pending_feedback is not None:
                                status = "Feedback is already sending"
                                continue
                            if feedback_attempt is None or result.message != feedback_attempt[0]:
                                feedback_attempt = (result.message, uuid4())
                            feedback = require_feature(Feature.FEEDBACK)
                            pending_feedback = submit_waking(feedback.submit, *feedback_attempt)
                            status = "Sending feedback…"
                            draft, caret, operation = "", 0, uuid4().hex
                            input_history.reset()
                            restored_input = None
                            continue
                        if isinstance(result, WorkflowInspection):
                            last_workflow_inspection = result.text
                        if result is Action.DETACH:
                            remember_command()
                            draft, caret = "", 0
                            operation = uuid4().hex
                            store_view()
                            surfaces.close_cleanly()
                            return None
                        if not isinstance(result, (Overlay, FollowLink)):
                            overlay, selected = "", 0
                        if isinstance(result, AgentUi):
                            agent_ui = result.policy.value
                        if result is Action.RELOAD or isinstance(result, AgentUi):
                            draft, caret = "", 0
                            store_view()
                            return TerminalExit.RELOAD
                        if isinstance(result, FollowLink) and shown:
                            selected = (
                                shown["cause"]
                                if result.link is Link.CAUSE
                                else journal.research_link(shown, result.link.value)
                            )
                            detail_offset = 0
                        elif isinstance(result, (Overlay, Dock, StatusRow, View, Layout, Panel, SelectEvent, NotifyChange)):
                            status = apply_result(result)
                        elif result is Action.PICKER:
                            active_mode, status, outcome = terminal_modes.open_picker(
                                command, client, submit_waking, workspace, profile, profile_revision, status
                            )
                            if active_mode is not None:
                                trace, follow = False, True
                        elif result is Action.MANAGER:
                            if surfaces.approval_pending:
                                raise ValueError("Approval pending")
                            manager.open(client, manager_workspace, persistent=save is not discard_view)
                            trace, follow = False, True
                        elif result is Action.COMPACT:
                            overlay, detail_offset = slash.compact(client, operation), 0
                        elif isinstance(result, Research):
                            research = require_feature(Feature.RESEARCH)
                            overlay, reviewed = research.terminal_handoff(
                                client, result.text, operation, reviewed
                            )
                            detail_offset = 0
                        elif isinstance(result, Cancel):
                            status = live.request_cancel(ui_jobs, client, result.turn, current_turn)
                        elif isinstance(result, Steer):
                            if draft_steering is None or draft_steering.operation != operation:
                                draft_steering = live.steering_draft(result.text, operation, current_turn)
                            store_view()
                            status = live.send_steering(client, draft_steering)
                            steering_operation = (draft_steering.turn, draft_steering.operation)
                            draft_steering = None
                        elif isinstance(result, Withdraw):
                            try:
                                status = type_ahead.withdraw(
                                    typed_ahead, parse_position(result.position), deliveries,
                                    submit_waking, client,
                                ).status
                            except (NoTypeAhead, TypeAheadInFlight) as error:
                                status = str(error)
                            store_view()
                        elif isinstance(result, Failed):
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
                        elif isinstance(result, OpenRun):
                            status = run_switch.request(ui_jobs, client, Client, result)
                        elif isinstance(result, Skills):
                            status = skills_job.request(
                                ui_jobs, operator, client, workspace, result, operation
                            )
                        elif pending is not None:
                            # Trial and operator commands wait for the pending background command.
                            status = "Waiting for the active turn…"
                            continue
                        elif result is Action.TRIAL:
                            campaign = require_feature(Feature.CAMPAIGN)
                            inputs = terminal_commands.trial_inputs(trial_environ)
                            pending = submit_waking(
                                campaign.plan_candidate,
                                client, inputs.incumbent, inputs.baseline, inputs.profile,
                            )
                            status = "Comparing public evidence"
                        else:  # Operate, or a FollowLink with no event shown
                            answer, pending, submits_turn = terminal_commands.execute(
                                result.text, client, workspace, operation, operator, submit_waking
                            )
                            if pending is None:
                                overlay, detail_offset = answer, 0
                            else:
                                status = "Working…"
                            if submits_turn:
                                submitted_turn = operation
                except (OSError, ValueError, KeyError, EditionUnavailable, NoFailedInput) as error:
                    status = pending_draft_status(error)
                    if isinstance(error, SteerRefused):
                        commands.append(error.record(journal.cursor))  # qra27: one lasting line
                    if slash.records_failed_outcome(draft):
                        remember_command()
                        finish_picker({"outcome": str(error)})
                    continue
                if not slash_command:
                    ux.record_prompt(draft)
                if slash_command:
                    remember_command()
                    if outcome:
                        commands[-1]["payload"]["outcome"] = outcome
                        status = ""
                    overlay_command = slash.echo_command(draft)
                    if pending is not old_pending:
                        pending_command = slash.public_command(draft)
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
            (draft, caret, selected, offset, follow, detail_offset, panels.group) != prior
            or len(commands) != command_count
            or paste_at_start is not None
        )
        if paste_origin is None and changed:
            original_draft = paste_at_start[0] if paste_at_start is not None else prior[0]
            if draft and draft != original_draft and not paste_aborted:
                if (
                    restored_input is not None
                    and restored_input.revision(draft) is DraftRevision.RESEND
                ):
                    operation = restored_input.identity
                else:
                    operation = uuid4().hex
            store_view()
