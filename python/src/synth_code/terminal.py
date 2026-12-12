"""Interactive conversation, history navigation and durable composer state."""

from __future__ import annotations

import curses
import sys
import time
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from uuid import uuid4

from . import (
    context_panel,
    permission_mode,
    slash,
    terminal_commands,
    terminal_layout,
    terminal_modes,
    terminal_ux,
)
from .agent_panels import agent_panels
from .client import Client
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
from .job_tray import job_rows, project_tray, stop_owned_job
from .live_turns import LiveTurns, submit, wake_after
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
from .terminal_clipboard import Clipboard, TranscriptSelection
from .terminal_footer import Footer, FooterAccounting, accounting_enabled
from .terminal_journal import JOURNAL_ERRORS, TerminalJournal
from .terminal_modes import Accounts, Permissions, UiMode
from .terminal_surfaces import TerminalExit, TerminalSurfaces
from .terminal_viewport import TerminalViewport
from .turn_phase import steering_target
from .turn_status import turn_status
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
    wake = inp.wake
    with client.subscribe(wake=wake, with_history=True) as subscription:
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
    ui_jobs = UiWorker(submit_waking)
    clipboard = clipboard_factory(ui_jobs)
    run_switch = RunSwitch()
    skills_job = SkillsJob()
    failed_seen = len(deliveries.failed)
    type_ahead = TypeAhead()
    retry_shown = ""
    tray_selection = None
    stop_candidate = None
    followed_job = None
    agent_ui = saved.get("agent_ui", "on")
    frame_cache: dict[str, object] = {}
    force_redraw = True
    input_history = InputHistory()
    live = LiveTurns()
    steering_operation = submitted_turn = None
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
    journal = TerminalJournal(client, input_history, live, panels, subscription)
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
    last_workflow_inspection = ""
    # `/context` rows docked above the composer; the transcript stays in view (`Dock`).
    dock: Dock | None = None
    tool_overlay = False
    saved_operation = saved.get("operation")
    operation = saved_operation or uuid4().hex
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
        payload = {"summary": draft, "operation": operation}
        if commands and commands[-1]["payload"].get("operation") == operation:
            commands[-1]["payload"] = payload
            return
        commands.append({"seq": journal.cursor, "kind": "terminal.command", "payload": payload})

    def store_view():
        retain_draft = slash.retain_draft(draft)
        save(
            {
                "commands": commands,
                "pending_inputs": deliveries.snapshot(),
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
        if isinstance(result, Overlay):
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
            InputOwner.TRAY: tray_selection is not None,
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
            InputOwner.PANEL: panels.group is not None,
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
            panels.back()
        elif owner is InputOwner.EVENT_DETAIL:
            selected = 0
        elif owner is InputOwner.JOURNAL:
            trace, follow = False, True
        else:
            raise ValueError(f"input owner {owner.value} has no close action")

    while True:
        changed, restored, error_status = deliveries.advance(client, draft)
        if restored is not None:
            draft, caret, operation = restored.text, len(restored.text), restored.identity
            restored_input = restored
        if len(deliveries.failed) > failed_seen:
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
        win_size = inp.window_size()
        if win_size is not None and win_size != screen.getmaxyx():
            curses.resize_term(win_size[0], win_size[1])
            force_redraw = True
        height, width = screen.getmaxyx()
        if take_panel_request():
            panels.open("side")
        status, journal_status = journal.update(status, steering_operation, surfaces.observe)
        surfaces.update()
        if (decided := surfaces.take_decision_message()) is not None:
            status = decided
        if surfaces.side_panel_requested:
            surfaces.side_panel_requested = False
            if not surfaces.approval_pending:
                panels.open("side")
        panes = terminal_layout.geometry(
            height, width, panels.group is not None, mounted=surfaces.side,
            draft=draft, caret=caret, state=client.state, preview_worker=preview_worker
        )
        content_width, view = panes.core_width, panes.capacity
        retained_jobs = job_rows(surfaces.host.sources)
        jobs = [job for job in retained_jobs if job.active]
        if followed_job is not None:
            current = next((job for job in retained_jobs if job.selection_key == followed_job), None)
            if surfaces.approval_pending or current is None:
                followed_job, overlay, overlay_command = None, "", ""
            else:
                overlay = current.summary + "\n" + current.tail
                if not current.active:
                    followed_job = None
        job_ids = [job.selection_key for job in jobs]
        tray, tray_selection, stop_candidate, painted_stop = project_tray(
            jobs, job_ids, tray_selection, stop_candidate, client, view, content_width,
            blocked=surfaces.approval_pending,
        )
        view -= len(tray)
        history_inserted, status, selected = journal.apply_history_requests(status, selected)
        if history_inserted:
            viewport.invalidate()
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
            context_panel.fit(dock.render(content_width), view - context_panel.TRANSCRIPT_ROWS_MIN)
            if dock is not None else []
        )
        view = max(1, view - len(docked))
        agent_binding, side_binding = journal.model_bindings({})
        side_models = journal.side_model_bindings()
        shown = journal.inspect(selected, submit_waking)
        if completion_draft != draft:
            completion_draft, completion_index, dismissed = draft, 0, False
        choices = (
            composer_choices(draft)
            if not dismissed
            and active_mode is None
            and not panels.focused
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
        if draft or shown or panels.group or active_mode is not None or (overlay and not tool_overlay):
            surfaces.close_tool()
        tool_detail = surfaces.tool_detail(journal, viewport, content_width)
        if tool_detail is not None:
            overlay, overlay_command = tool_detail
            tool_overlay = True
        elif tool_overlay:
            overlay, overlay_command, tool_overlay = "", "", False
        ui_clear = not (overlay or shown or surfaces.approval_pending or active_mode or
                        choices or picker)
        glyph_permitted = ui_clear and not (
            draft or panes.side_only or panels.group or trace or stop_candidate is not None
            or paste_buffer is not None or surfaces.agent_ui.pending is not None or agent_ui == "off"
        )
        glyph_preview.reconcile(permitted=glyph_permitted)
        mounted_side, mounted_inline, agent_prompt, shown_card = surfaces.compose_frame(
            width, panes, view, legacy=panels.group is not None, protected=not ui_clear,
            inspecting=bool(overlay or shown or choices or picker or panes.side_only),
            allow_agent=ui_clear and agent_ui != "off" and glyph_preview.opened is None,
            stop_pending=stop_candidate is not None, timeline=journal.timeline,
            current_turn=current_turn, live=live, draft_active=bool(draft),
        )
        if glyph_permitted and surfaces.host.focus is None and tray_selection is None and surfaces.group_focus is None:
            mounted_side = glyph_preview.decorate(mounted_side)
            mounted_inline = glyph_preview.decorate(mounted_inline)
        view = max(1, view - len(mounted_inline))
        panels.offset = min(panels.offset, max(0, len(side) - view))
        end_offset = max(0, len(projected) - view)
        offset = terminal_layout.follow_window(len(projected), view, offset, follow=follow).offset
        if ui_clear and agent_ui != "off":
            agent_row = surfaces.agent_ui.position(viewport)
            if agent_row is not None:
                follow, offset = False, min(agent_row, end_offset)
        tool_selection_permitted = not (
            draft or shown or overlay or panels.group or active_mode is not None or surfaces.approval_pending
        )
        visible = viewport.visible_transcript(
            overlay=overlay, shown=shown, overlay_command=overlay_command, detail_offset=detail_offset,
            offset=offset, capacity=view, width=content_width, panel_open=bool(panels.group),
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
            panes.side_only or overlay or shown or trace or panels.group or
            surfaces.approval_pending or active_mode is not None or picker or choices or draft
            or glyph_preview.opened
        )
        if selectable:
            selection.paint(body, selection_frame)
        else:
            selection.clear()
        waiting_label = surfaces.approvals.waiting_label(current_turn) if current_turn else ""
        applying_decision = bool(current_turn and surfaces.approvals.applying_decision(current_turn))
        frame_now = time.time()
        live_status = (
            live.status_line(
                current_turn, waiting_for_approval=waiting_label, now=frame_now,
            ) if current_turn and not (picker or choices or applying_decision) else ""
        )
        window = terminal_layout.follow_window(len(projected), view, offset, follow=follow)
        if indicator := window.new_rows_indicator():
            live_status = f"{live_status} · {indicator}" if live_status else indicator
        if inp.window_size() not in (None, (height, width)):
            # The terminal resized while this frame was being composed. Painting it
            # would lay out the old geometry on the new screen (a torn frame), so
            # compose again at the new size instead.
            continue
        read_accounting = transcript_painted and accounting_enabled(
            client.viewer, profile, journal_status,
        )
        accounting = footer_accounting.update(submit_waking, time.monotonic(), read_accounting)
        footer = Footer.project(
            profile, journal.models, live.active.get(current_turn), workspace, accounting,
            status=turn_status(
                live, current_turn, journal.timeline,
                awaiting_approval=bool(waiting_label), applying_decision=applying_decision,
                connection=journal.connection,
                delivery_gaps=journal.delivery_gaps,
            ),
            now=frame_now,
            rex_panels=rex_panels.update(client, submit_waking, time.monotonic()) if rex_panels else None,
        )
        inline_visible = terminal_layout.draw(
            screen,
            styles,
            version_label=version_label,
            reattached=bool(saved_operation),
            agent_binding=agent_binding,
            active_core_model=live.core_model_label(),
            side_binding=side_binding,
            status=surfaces.approvals.status or journal_status or status or surfaces.status or str(surfaces.approvals_unavailable or "") or failed_hint(deliveries),
            draft=draft,
            body=body,
            mode=mode,
            hidden_badge=surfaces.hidden_badge,
            panes=panes,
            side=side if panels.group else mounted_side,
            side_offset=panels.offset if panels.group else 0,
            roster=panels.roster_rows(panes.side_width, side_models)
            if panes.side_start is not None and not panels.group and ui_clear else (),
            panel_title=panels.title(width=panes.side_width) if panels.group else "Views",
            mounted_inline=mounted_inline,

            panel_group=panels.group,
            subagents=panels.subagent_summary(),
            summary=(
                "" if journal.history_at is None
                else terminal_layout.side_footer_summary(panels.side_summary(), client.edition, pack())
            ),
            picker=picker,
            workflow=shown_monitor,
            recipient=live_status, tray=tray, type_ahead=typed_rows, dock=docked, footer=footer,
            choices=choices,
            completion_index=completion_index,
            cache=frame_cache,
            force=force_redraw,
            rex_tools=surfaces.rex_tools,
            visible_tools=visible_tools,
        )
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
            footer_accounting.wait_ms(now, read_accounting),
            rex_panels.wait_ms(now) if rex_panels else None,
            1000 if tray and any(job.started_at_ns is not None for job in jobs) else None,
            surfaces.live_timeout_ms(now),
            footer.status.next_tick_ms(footer.now),
            live.spinner_tick_ms(current_turn, footer.now, waiting_for_approval=waiting_label),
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
            if isinstance(active_mode, Permissions):
                active_mode, status = terminal_modes.permission_key(
                    active_mode, key, client, profile, profile_revision, status, ui_jobs
                )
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
            if tray and not (draft or overlay or shown or panels.group or surfaces.approval_pending):
                selected_job = jobs[job_ids.index(tray_selection)] if tray_selection in job_ids else None
                can_stop_job = selected_job is not None and selected_job.can_stop(client)
                if stop_candidate is not None:
                    if (
                        key == "y" and stop_candidate == painted_stop == tray_selection
                        and pending is None and can_stop_job
                    ):
                        pending = submit_waking(stop_owned_job, client, selected_job)
                        pending_command = "Stop job"
                    stop_candidate = None
                    continue
                if key == "x" and selected_job is not None:
                    if can_stop_job:
                        stop_candidate = tray_selection
                    else:
                        status = "Job source is read-only"
                    continue
                if key == curses.KEY_DOWN or (tray_selection is not None and key == curses.KEY_UP):
                    index = job_ids.index(tray_selection) if tray_selection in job_ids else -1
                    tray_selection = job_ids[(index + (1 if key == curses.KEY_DOWN else -1)) % len(jobs)]
                    continue
                if selected_job is not None and key in (10, 13, "f"):
                    followed_job = selected_job.selection_key
                    overlay, overlay_command = selected_job.summary + "\n" + selected_job.tail, "Job"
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
            if panels.group and key == 9 and not choices:
                panels.focused = not panels.focused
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
            if key in (2, curses.KEY_F2, curses.KEY_F3) and side_agents_available(client.edition, pack()):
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
                return None
            elif (edited := ux.composer_key(key, draft)) is not None:
                if edited.draft != draft:
                    draft, caret, operation = edited.draft, len(edited.draft), uuid4().hex
                status = edited.status_line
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
                            status = live.control(client, "steer", result.text, operation, current_turn)
                            steering_operation = operation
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
                    overlay_command = draft
                    if pending is not old_pending:
                        pending_command = draft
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
