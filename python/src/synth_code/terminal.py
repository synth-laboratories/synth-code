"""Interactive conversation, history navigation and durable composer state."""

from __future__ import annotations

import curses
import os
import sys
import time
from uuid import uuid4

from . import slash, subscriptions, terminal_layout
from .agent_panels import agent_panels
from .client import Client
from .composer_delivery import RETRY_STATUS, ComposerDelivery, DraftRevision
from .edition import EditionUnavailable, Feature, require_feature, side_agents_available
from .image_preview import PreviewWorker
from .image_input import is_slash_command
from .job_tray import job_rows, project_tray, stop_owned_job
from .live_turns import LiveTurns, submit, wake_after
from .model_picker import ModelPicker, ServiceTierPicker
from .operator import operator
from .panel_request import panel_requests, visible_monitor
from .terminal_clipboard import TranscriptSelection, copy_last_reply, copy_text
from . import terminal_commands, terminal_modes
from .terminal_modes import Accounts, Permissions, UiMode
from .terminal_footer import Footer, FooterAccounting, accounting_enabled
from .terminal_journal import JOURNAL_ERRORS, TerminalJournal
from .terminal_surfaces import TerminalExit, TerminalSurfaces
from .terminal_viewport import TerminalViewport
from .view import (
    InputDecoder,
    InputHistory,
    TerminalInput,
    apply_composer_edit,
    decode_batch,
    is_composer_text,
)

__all__ = ["terminal"]


def terminal(
    screen, client, saved, save, workspace=None, *,
    prompt=None, development=False, scrollback=None, after_first_paint=None,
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
                terminal_layout.header_version(development=development), scrollback, after_first_paint,
            )
    finally:
        client.terminal_policy = None
        inp.close()


def _terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, scrollback=None, after_first_paint=None,
):
    wake = inp.wake
    with client.subscribe(wake=wake, with_history=True) as subscription:
        return _run_terminal(
            screen, client, saved, save, workspace, take_panel_request, inp, prompt,
            version_label, subscription, wake, scrollback, after_first_paint,
        )


def _run_terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, subscription, wake, scrollback=None, after_first_paint=None,
):
    def submit_waking(*args, **kwargs):
        return wake_after(submit(*args, **kwargs), wake)

    transcript_painted = False
    footer_accounting = FooterAccounting()
    preview_worker = PreviewWorker(submit_waking)
    deliveries = ComposerDelivery(saved.get("pending_inputs", []), submit_waking)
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
    panels = agent_panels(saved.get("seen_findings", {}), client.edition)
    journal = TerminalJournal(client, input_history, live, panels, subscription)
    surfaces = TerminalSurfaces(client, wake)
    viewport = TerminalViewport(journal, commands, surfaces)
    selection = TranscriptSelection()
    status = saved.get("view_warning", "")
    offset = saved.get("offset", 0)
    follow = saved.get("follow", True)
    draft = saved.get("draft", "")
    caret = min(len(draft), saved.get("caret", len(draft)))
    selected = saved.get("event", 0)
    detail_offset = saved.get("detail_offset", 0)
    overlay = ""
    tool_overlay = False
    operation = saved.get("operation") or uuid4().hex
    # The undelivered input last put back into the draft; while the draft still holds its
    # exact text, sending it reuses the input's id (`DraftRevision.RESEND`).
    restored_input = None
    pending = None
    active_mode: UiMode = None
    completion_draft = None
    completion_index = 0
    dismissed = False
    reviewed = None
    paste_origin = None
    if prompt is not None:
        submitted_turn = uuid4().hex
        try:
            deliveries.enqueue(prompt, submitted_turn)
        except (OSError, ValueError) as error:
            draft, caret = prompt, len(prompt)
            status = f"Pending draft · {error}"
        selected, trace, follow = 0, False, True

    def detach():
        if scrollback is not None:
            scrollback.capture(journal, commands, panes.core_width)

    def remember_command():
        payload = {"summary": draft, "operation": operation}
        commands.append({"seq": journal.cursor, "kind": "terminal.command", "payload": payload})

    def store_view():
        save(
            {
                "commands": commands,
                "pending_inputs": deliveries.snapshot(),
                "seen_findings": panels.seen,
                "agent_ui": agent_ui,
                "draft": draft,
                "caret": caret,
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

    while True:
        changed, restored, error_status = deliveries.advance(client, draft)
        if restored is not None:
            draft, caret, operation = restored.text, len(restored.text), restored.identity
            restored_input = restored
        if error_status:
            status = error_status
        elif status.startswith(RETRY_STATUS + " "):
            status = ""
        if changed:
            store_view()
        if pending is not None and pending.done():
            result_overlay, status = terminal_commands.command_result(client, pending, pending_command)
            if result_overlay is not None:
                overlay, overlay_command, detail_offset = result_overlay, pending_command, 0
            pending = None
            pending_command = ""
        win_size = inp.window_size()
        if win_size is not None and win_size != screen.getmaxyx():
            curses.resize_term(win_size[0], win_size[1])
            force_redraw = True
        height, width = screen.getmaxyx()
        if take_panel_request():
            panels.open("side")
        status, journal_status = journal.update(status, steering_operation, surfaces.observe)
        surfaces.update()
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
        view = max(1, view - bool(shown_monitor))
        current_turn = live.current(submitted_turn)
        agent_binding, side_binding = journal.model_bindings({})
        shown = journal.inspect(selected, submit_waking)
        offset = viewport.update(panes, view, offset, follow=follow, trace=trace, side_binding=side_binding)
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
                        slash.completions(draft, client.edition))
        mounted_side, mounted_inline, agent_prompt, shown_card = surfaces.compose_frame(
            width, panes, view, legacy=panels.group is not None, protected=not ui_clear,
            inspecting=bool(overlay or shown), allow_agent=ui_clear and agent_ui != "off",
            stop_pending=stop_candidate is not None, timeline=journal.timeline,
            current_turn=current_turn, live=live,
        )
        view = max(1, view - len(mounted_inline))
        panels.offset = min(panels.offset, max(0, len(side) - view))
        end_offset = max(0, len(projected) - view)
        offset = end_offset if follow else min(max(0, offset), end_offset)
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
        mode = "Event detail" if shown else "Journal" if trace else ""
        if completion_draft != draft:
            completion_draft, completion_index, dismissed = draft, 0, False
        choices = (
            slash.completions(draft, client.edition)
            if not dismissed
            and active_mode is None
            and not panels.focused
            else []
        )
        picker, active_mode, status = terminal_modes.rows(
            active_mode, client, profile, content_width, finish_picker, status
        )
        selection_frame = (offset, content_width)
        selectable = not (
            panes.side_only or overlay or shown or trace or panels.group or
            surfaces.approval_pending or active_mode is not None or picker or choices or draft
        )
        if selectable:
            selection.paint(body, selection_frame)
        else:
            selection.clear()
        live_status = (
            live.status_line(current_turn) if current_turn and not (picker or choices) else ""
        )
        if live_status and not follow and offset < end_offset:
            live_status += " · Output below"
        if inp.window_size() not in (None, (height, width)):
            # The terminal resized while this frame was being composed. Painting it
            # would lay out the old geometry on the new screen (a torn frame), so
            # compose again at the new size instead.
            continue
        read_accounting = transcript_painted and accounting_enabled(
            client.viewer, profile, journal_status,
        )
        accounting = footer_accounting.update(submit_waking, time.monotonic(), read_accounting)
        footer = Footer.project(profile, journal.models, live.active.get(current_turn), workspace, accounting)
        inline_visible = terminal_layout.draw(
            screen,
            styles,
            version_label=version_label,
            agent_binding=agent_binding,
            active_core_model=live.core_model_label(),
            side_binding=side_binding,
            status=journal_status or status or surfaces.approvals.status or surfaces.status or str(surfaces.approvals_unavailable or "") or ("Queued" if submitted_turn in live.queued_inputs else ""),
            draft=draft,
            body=body,
            mode=mode,
            panes=panes,
            side=side if panels.group else mounted_side,
            side_offset=panels.offset if panels.group else 0,
            panel_title=panels.title() if panels.group else "Views",
            mounted_inline=mounted_inline,

            panel_group=panels.group,
            subagents=panels.subagent_summary(),
            summary=terminal_layout.side_footer_summary(viewport.summary, client.edition),
            picker=picker,
            workflow=shown_monitor,
            recipient=live_status, tray=tray, footer=footer,
            choices=choices,
            completion_index=completion_index,
            cache=frame_cache,
            force=force_redraw,
            rex_tools=surfaces.rex_tools,
            visible_tools=visible_tools,
        )
        if not transcript_painted and journal.history_at is not None:
            transcript_painted = True
            if after_first_paint is not None:
                after_first_paint()
            wake()
        force_redraw = False
        now = time.monotonic()
        deadlines = (
            decoder.timeout_ms(now), deliveries.timeout_ms(now),
            footer_accounting.wait_ms(now, read_accounting),
            1000 if tray and any(job.started_at_ns is not None for job in jobs) else None,
            surfaces.live_timeout_ms(now),
        )
        wait_ms = min((timeout for timeout in deadlines if timeout is not None), default=None)
        did_resize = inp.poll(0 if viewport.rewrapping else wait_ms)
        prior = (draft, caret, selected, offset, follow, detail_offset, panels.group)
        command_count = len(commands)
        paste_at_start = paste_origin
        paste_aborted = False
        decoded = [("resize", 0)] if did_resize else []
        if inp.buf:
            decoded.extend(decode_batch(inp, decoder, time.monotonic))
        elif timed_out := decoder.on_timeout(time.monotonic()):
            decoded.append((timed_out, 0))
        for kind, stroke in decoded:
            if kind == "eof":
                if paste_origin is not None:
                    draft, caret, operation = paste_origin
                store_view()
                return detach()
            if kind == "resize":
                sz = inp.window_size()
                if sz is not None:
                    curses.resize_term(sz[0], sz[1])
                else:
                    curses.update_lines_cols()
                force_redraw = True
                shown_card = painted_stop = agent_prompt = None
                continue
            if kind in ("wheel_up", "wheel_down"):
                step = -3 if kind == "wheel_up" else 3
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
            if kind == "paste_mode":
                paste_origin = (draft, caret, operation) if stroke else None
                continue
            if kind == "paste_cancel":
                if paste_origin is not None:
                    draft, caret, operation = paste_origin
                paste_origin = None
                paste_aborted = True
                status = "Incomplete paste discarded"
                continue
            if kind == "interrupt":
                if current_turn:
                    try:
                        status = live.control(client, "cancel", "", operation, current_turn)
                    except JOURNAL_ERRORS as error:
                        status = f"Cancel turn {current_turn} · {error}"
                elif active_mode is not None:
                    active_mode = terminal_modes.back(active_mode, finish_picker, cancel=True)
                elif choices:
                    dismissed = True
                elif draft:
                    draft, caret = "", 0
                    input_history.reset()
                continue
            if kind == "detach":
                if selection.rows and not stroke:
                    selection.clear()
                    continue
                if surfaces.close_tool():
                    if tool_overlay:
                        overlay, overlay_command, tool_overlay = "", "", False
                    continue
                if followed_job is not None or overlay_command == "Job":
                    followed_job, overlay, overlay_command = None, "", ""
                    continue
                if tray_selection is not None:
                    tray_selection, stop_candidate = None, None
                    continue
                if surfaces.group_focus is not None:
                    surfaces.group_focus = None
                    continue
                if active_mode is not None:
                    active_mode = terminal_modes.back(active_mode, finish_picker)
                    continue
                if choices and not stroke:
                    dismissed = True
                    continue
                if panels.group:
                    panels.back()
                    continue
                if (
                    draft, caret, selected, offset, follow, detail_offset, panels.group
                ) != prior or len(commands) != command_count:
                    store_view()
                return detach()
            if kind == "paste_text":
                if active_mode is None:
                    panels.focused = False
                    if len(draft) < 2048:
                        draft = draft[:caret] + stroke + draft[caret:]
                        caret += 1
                continue
            if kind == "edit":
                if active_mode is None:
                    draft, caret, _ = apply_composer_edit(draft, caret, stroke)
                continue
            if kind != "key":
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
                    active_mode, key, client, profile, profile_revision, status
                )
                continue
            if completion_draft != draft:
                completion_draft, completion_index, dismissed = draft, 0, False
                choices = (
                    slash.completions(draft, client.edition)
                    if active_mode is None and not panels.focused
                    else []
                )
            if key == 12:
                force_redraw = True
                continue
            if key == 18:
                store_view()
                return TerminalExit.RELOAD
            if isinstance(active_mode, (ModelPicker, ServiceTierPicker)):
                active_mode, status = terminal_modes.model_key(active_mode, key, finish_picker, status)
                continue
            if isinstance(active_mode, Accounts):
                active_mode, status, replacement = terminal_modes.account_key(
                    active_mode, key, client, profile, profile_revision, finish_picker, status
                )
                if replacement is not None:
                    draft, caret = replacement, len(replacement)
                continue
            if (
                not draft
                and surfaces.approvals.cards
                and isinstance(stroke, str)
                and stroke in ("a", "d", "v")
                and inline_visible
                and shown_card == (surfaces.approvals.focused.effect, surfaces.approvals.focused.digest)
                and (message := surfaces.approval_key(stroke, painted=shown_card, input_kind=kind)) is not None
            ):
                status = message
                shown_card = None
                continue
            if not draft and isinstance(stroke, str) and stroke in ("a", "d", "v") and surfaces.approvals.cards:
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
                    copy_text("\n".join(selection.rows), label="Selection")
                    if selection.rows
                    else copy_last_reply(journal.timeline, client)
                )
                continue
            if not draft and surfaces.select_group(key, visible_groups):
                continue
            if not draft and not (overlay or shown or panels.group) and surfaces.navigate(key):
                continue
            if key == curses.KEY_BTAB and not panels.focused:
                mode = "manual" if profile.get("permissions") == "yolo" else "yolo"
                try:
                    status = slash.permissions(client, profile, profile_revision, mode)
                except (ValueError, OSError) as error:
                    status = str(error)
                continue
            if panels.group and key == 9 and not choices:
                panels.focused = not panels.focused
                continue
            if panels.focused and isinstance(key, str):
                panels.focused = False
            if choices:
                if key in (curses.KEY_UP, curses.KEY_DOWN):
                    step = 1 if key == curses.KEY_DOWN else -1
                    completion_index = (completion_index + step) % len(choices)
                    continue
                if key in (9, 10, 13):
                    draft, consumed = terminal_modes.complete(draft, key, choices[completion_index])
                    caret = len(draft)
                    if consumed:
                        completion_draft, dismissed = draft, True
                        continue
            if key in (2, curses.KEY_F2, curses.KEY_F3) and side_agents_available(client.edition):
                group = "subagents" if key == curses.KEY_F3 else "side"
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
                store_view()
            elif (
                key in (curses.KEY_PPAGE, curses.KEY_NPAGE)
                and panes.side_start is not None
            ):
                direction = 1 if key == curses.KEY_NPAGE else -1
                terminal_layout.move_panel(panels, side, view, direction * view)
            elif key in (4, 27):
                return detach()
            elif (shown or overlay) and key in (curses.KEY_DOWN, curses.KEY_UP):
                step = 1 if key == curses.KEY_DOWN else -1
                detail_offset = terminal_layout.scroll(detail_offset, visible.details, view, step)
            elif key in (curses.KEY_UP, curses.KEY_DOWN):
                direction = -1 if key == curses.KEY_UP else 1
                if recalled := input_history.move(direction, draft, caret):
                    draft, caret = recalled
                    operation = uuid4().hex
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
                try:
                    slash_command = is_slash_command(draft)
                    command = slash.resolve(draft, client.edition) if slash_command else None
                    info = (
                        slash.overlay(command, client)
                        if command and command.name != "model"
                        else None
                    )
                    if command and command.name == "exit":
                        remember_command()
                        draft, caret = "", 0
                        operation = uuid4().hex
                        store_view()
                        return detach()
                    outcome = None
                    old_pending = pending
                    if (
                        command
                        and info is None
                        and command.name not in ("cause", "grade", "constraint")
                    ):
                        overlay, selected = "", 0
                    if command and command.name == "layout":
                        if command.rest.startswith("agent-ui "):
                            policy = command.rest.removeprefix("agent-ui ").strip()
                            if policy not in {"on", "ask", "off"}:
                                raise ValueError("Expected agent-ui on, ask or off")
                            agent_ui = policy
                            draft, caret = "", 0
                            store_view()
                            return TerminalExit.RELOAD
                        if command.rest == "reload":
                            draft, caret = "", 0
                            store_view()
                            return TerminalExit.RELOAD
                        surfaces.command(command.rest)
                        status = ""
                    elif info is not None:
                        overlay, selected, detail_offset = info, 0, 0
                        status = ""
                    elif command and command.name in terminal_modes.PICKER_COMMANDS:
                        active_mode, status, outcome = terminal_modes.open_picker(
                            command, client, submit_waking, workspace, profile, profile_revision, status
                        )
                        if active_mode is not None:
                            trace, follow = False, True
                    elif command and command.name == "login":
                        if client.viewer is not None:
                            raise ValueError("Login requires the owner terminal")
                        status = subscriptions.synth_login(command.rest)
                    elif command and command.name == "compact":
                        overlay, detail_offset = slash.compact(client, operation), 0
                    elif command and command.name in ("sideagents", "mcp", "subagents"):
                        terminal_commands.side_command(command, panels)
                        status = ""
                    elif command and command.name == "sidebar":
                        panels.open(None if panels.group == "side" else "side")
                    elif command and command.name == "trace":
                        trace, follow, overlay, selected = True, True, "", 0
                    elif command and command.name in ("new", "resume"):
                        if command.name == "resume" and not command.rest:
                            overlay, selected, detail_offset = (
                                slash.resume_menu(client),
                                0,
                                0,
                            )
                        else:
                            requested = terminal_commands.switch_run(command, client, Client)
                            remember_command()
                            draft, caret = "", 0
                            operation = uuid4().hex
                            store_view()
                            return requested
                    elif command and command.name == "event":
                        requested = int(command.rest)
                        if not 1 <= requested <= cursor:
                            raise ValueError("Unknown event")
                        overlay = ""
                        selected = requested
                        detail_offset = 0
                    elif draft.partition(" ")[0] in (
                        "/explain",
                        "/preference",
                        "/recommend",
                        "/choose",
                    ):
                        research = require_feature(Feature.RESEARCH)
                        overlay, reviewed = research.terminal_handoff(
                            client, draft[1:], operation, reviewed
                        )
                        detail_offset = 0
                    elif command and command.name == "back":
                        trace, follow = False, True
                        overlay = ""
                        selected = 0
                    elif draft in ("/cause", "/grade", "/constraint") and shown:
                        selected = (
                            shown["cause"]
                            if draft == "/cause"
                            else journal.research_link(shown, draft[1:])
                        )
                        detail_offset = 0
                    elif draft == "/trial" and pending is None:
                        campaign = require_feature(Feature.CAMPAIGN)
                        pending = submit_waking(
                            campaign.plan_candidate,
                            client,
                            os.environ["SYNTH_CODE_INCUMBENT"],
                            os.environ["SYNTH_CODE_BASELINE"],
                            os.environ["SYNTH_CODE_PROFILE"],
                        )
                        status = "Comparing public evidence"
                    elif command and command.name in ("steer", "cancel"):
                        status = live.control(
                            client, command.name, command.rest, operation, current_turn
                        )
                        if command.name == "steer":
                            steering_operation = operation
                    elif not slash_command:
                        deliveries.enqueue(draft, operation, current_turn)
                        wake()
                        overlay, selected, trace, follow = "", 0, False, True
                        submitted_turn = operation
                        status = ""
                    elif pending is None:
                        answer, pending, submits_turn = terminal_commands.execute(
                            draft[1:], client, workspace, operation, operator, submit_waking
                        )
                        if pending is None:
                            overlay, detail_offset = answer, 0
                        else:
                            status = "Working…"
                        if submits_turn:
                            submitted_turn = operation
                    else:
                        status = "Waiting for the active turn…"
                        continue
                except (OSError, ValueError, KeyError, EditionUnavailable) as error:
                    status = f"Pending draft · {error}"
                    if draft.split()[0] in ("/model", "/providers"):
                        remember_command()
                        finish_picker({"outcome": str(error)})
                    continue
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
            elif isinstance(key, str) and len(draft) < 2048:
                draft = draft[:caret] + key + draft[caret:]
                caret += 1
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
