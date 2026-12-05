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
from .image_input import is_slash_command
from .live_turns import LiveTurns, submit, wake_after
from .model_picker import ModelPicker, ServiceTierPicker, refresh_picker
from .operator import operator, preview
from .panel_request import panel_requests, visible_monitor
from .session import starter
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

def terminal(screen, client, saved, save, workspace=None, *, prompt=None, development=False):
    inp = TerminalInput(sys.stdin.fileno())
    try:
        with panel_requests(client) as take_panel_request:
            if (fd := take_panel_request.wake_fd) is not None:
                inp.external_wake = (fd,)
            return _terminal(
                screen, client, saved, save, workspace, take_panel_request, inp, prompt,
                terminal_layout.header_version(development=development),
            )
    finally:
        inp.close()


def _terminal(screen, client, saved, save, workspace, take_panel_request, inp, prompt, version_label):
    wake = inp.wake
    with client.subscribe(wake=wake, with_history=True) as subscription:
        return _run_terminal(
            screen, client, saved, save, workspace, take_panel_request, inp, prompt,
            version_label, subscription, wake,
        )


def _run_terminal(
    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
    version_label, subscription, wake,
):
    def submit_waking(*args, **kwargs):
        return wake_after(submit(*args, **kwargs), wake)

    deliveries = ComposerDelivery(saved.get("pending_inputs", []), submit_waking)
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
    status = saved.get("view_warning", "")
    offset = saved.get("offset", 0)
    follow = saved.get("follow", True)
    draft = saved.get("draft", "")
    caret = min(len(draft), saved.get("caret", len(draft)))
    selected = saved.get("event", 0)
    detail_offset = saved.get("detail_offset", 0)
    overlay = ""
    operation = saved.get("operation") or uuid4().hex
    # The undelivered input last put back into the draft; while the draft still holds its
    # exact text, sending it reuses the input's id (`DraftRevision.RESEND`).
    restored_input = None
    pending = None
    accounts = model_picker = permission_index = None
    account_index = action_index = 0
    completion_draft = None
    completion_index = 0
    dismissed = False
    reviewed = None
    paste_origin = None
    catalog = None
    capabilities = {}
    if prompt is not None:
        submitted_turn = uuid4().hex
        try:
            deliveries.enqueue(prompt, submitted_turn)
        except (OSError, ValueError) as error:
            draft, caret = prompt, len(prompt)
            status = f"Pending draft · {error}"
        selected, trace, follow = 0, False, True

    def remember_command():
        payload = {"summary": draft, "operation": operation}
        commands.append({"seq": journal.cursor, "kind": "terminal.command", "payload": payload})

    def store_view():
        save(
            {
                "commands": commands,
                "pending_inputs": deliveries.snapshot(),
                "seen_findings": panels.seen,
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
        elif status == RETRY_STATUS:
            status = ""
        if changed:
            store_view()
        if pending is not None and pending.done():
            try:
                value = pending.result()
                command_name = pending_command.split(maxsplit=1)[0] if pending_command else ""
                if isinstance(value, dict):
                    if command_name == "/composition":
                        value = slash.composition_result(value)
                    elif command_name == "/study" and "effect" not in value:
                        value = slash.study_result(value)
                if isinstance(value, str):
                    overlay_command = pending_command
                    overlay = value
                    detail_offset = 0
                    status = ""
                elif (
                    isinstance(value, dict)
                    and value.get("digest")
                    and value.get("effect")
                ):
                    overlay_command = pending_command
                    overlay = preview(client, value["effect"])
                    detail_offset = 0
                    status = f"Approval {value['effect']} {value['digest']}"
                else:
                    status = "" if isinstance(value, dict) else str(value)
            except Exception as error:  # noqa: BLE001 -- keep the composer usable after a provider failure.
                status = str(error)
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
            draft=draft, caret=caret, state=client.state
        )
        content_width, view = panes.core_width, panes.capacity
        history_inserted, status, selected = journal.apply_history_requests(status, selected)
        if history_inserted:
            viewport.invalidate()
        cursor, profile, profile_revision = journal.cursor, journal.profile, journal.profile_revision
        shown_monitor = visible_monitor(client, journal.workflow)
        view = max(1, view - bool(shown_monitor))
        current_turn = live.current(submitted_turn)
        if catalog and catalog.done() and not catalog.exception():
            capabilities = catalog.result()
        agent_binding, side_binding = journal.model_bindings(capabilities)
        shown = journal.inspect(selected, submit_waking)
        offset = viewport.update(panes, view, offset, follow=follow, trace=trace, side_binding=side_binding)
        projected, side = viewport.projected, viewport.side_rows
        mounted_side, mounted_inline = surfaces.compose(
            width, panes, view, legacy=panels.group is not None,
            protected=bool(overlay or shown or surfaces.approval_pending or
                           accounts is not None or model_picker is not None or
                           permission_index is not None or slash.completions(draft, client.edition)),
        )
        if surfaces.approvals.cards and not (overlay or shown):
            mounted_inline = terminal_layout.approval_rows(
                surfaces.approvals, content_width, view
            )
        view = max(1, view - len(mounted_inline))
        panels.offset = min(panels.offset, max(0, len(side) - view))
        end_offset = max(0, len(projected) - view)
        offset = end_offset if follow else min(max(0, offset), end_offset)
        visible = terminal_layout.detail_rows(
            overlay, shown, overlay_command, content_width
        )
        detail_offset = min(max(0, detail_offset), max(0, len(visible) - view))
        body = (
            visible[detail_offset : detail_offset + view]
            if overlay or shown
            else projected[offset : offset + view]
        )
        visible_groups = (
            viewport.highlight_groups(body, offset) if not (shown or overlay or panels.group) else {}
        )
        mode = "Event detail" if shown else "Journal" if trace else ""
        if completion_draft != draft:
            completion_draft, completion_index, dismissed = draft, 0, False
        choices = (
            slash.completions(draft, client.edition)
            if not dismissed
            and accounts is None
            and model_picker is None
            and permission_index is None
            and not panels.focused
            else []
        )
        picker, model_picker, status = refresh_picker(
            model_picker, finish_picker, status
        )
        if accounts is not None:
            lines = subscriptions.picker_lines(
                accounts, account_index, profile, subscriptions.ACTIONS[action_index]
            )
            picker.extend(terminal_layout.account_rows(lines, content_width))
        if permission_index is not None:
            picker = terminal_layout.permission_rows(profile, permission_index, slash.permission_modes(client.edition))
        live_status = (
            live.status_line(current_turn) if current_turn and not (picker or choices) else ""
        )
        if inp.window_size() not in (None, (height, width)):
            # The terminal resized while this frame was being composed. Painting it
            # would lay out the old geometry on the new screen (a torn frame), so
            # compose again at the new size instead.
            continue
        terminal_layout.draw(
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
            recipient=live_status,
            choices=choices,
            completion_index=completion_index,
            cache=frame_cache,
            force=force_redraw,
        )
        force_redraw = False
        now = time.monotonic()
        deadlines = (decoder.timeout_ms(now), deliveries.timeout_ms(now))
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
                return
            if kind == "resize":
                sz = inp.window_size()
                if sz is not None:
                    curses.resize_term(sz[0], sz[1])
                else:
                    curses.update_lines_cols()
                force_redraw = True
                continue
            if kind in ("wheel_up", "wheel_down"):
                step = -3 if kind == "wheel_up" else 3
                if panes.side_start is not None and stroke >= panes.side_start:
                    terminal_layout.move_panel(panels, side, view, step)
                elif shown or overlay:
                    detail_offset = terminal_layout.scroll(detail_offset, visible, view, step)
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
                elif model_picker is not None:
                    finish_picker({"outcome": "Unchanged"})
                    model_picker = None
                elif permission_index is not None:
                    permission_index = None
                elif accounts is not None:
                    finish_picker({"outcome": "Viewed accounts"})
                    accounts = None
                elif choices:
                    dismissed = True
                elif draft:
                    draft, caret = "", 0
                    input_history.reset()
                continue
            if kind == "detach":
                if surfaces.group_focus is not None:
                    surfaces.group_focus = None
                    continue
                if permission_index is not None:
                    permission_index = None
                    continue
                if choices and not stroke:
                    dismissed = True
                    continue
                if model_picker is not None:
                    if not model_picker.back():
                        finish_picker({"outcome": "Unchanged"})
                        model_picker = None
                    continue
                if accounts is None and panels.group:
                    panels.back()
                    continue
                if accounts is None:
                    if (
                        draft,
                        caret,
                        selected,
                        offset,
                        follow,
                        detail_offset,
                        panels.group,
                    ) != prior or len(commands) != command_count:
                        store_view()
                    return
                finish_picker({"outcome": "Viewed accounts"})
                accounts = None
                continue
            if kind == "paste_text":
                if permission_index is None and model_picker is None and accounts is None:
                    panels.focused = False
                    if len(draft) < 2048:
                        draft = draft[:caret] + stroke + draft[caret:]
                        caret += 1
                continue
            if kind == "edit":
                if permission_index is None and model_picker is None and accounts is None:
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
            if permission_index is not None:
                if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
                    step = -1 if key == curses.KEY_UP else 1
                    permission_index = (permission_index + step) % len(
                        slash.permission_modes(client.edition)
                    )
                elif key in (10, 13):
                    mode = slash.permission_modes(client.edition)[permission_index][0]
                    try:
                        status = slash.permissions(
                            client, profile, profile_revision, mode
                        )
                    except (ValueError, OSError) as error:
                        status = str(error)
                    permission_index = None
                continue
            if completion_draft != draft:
                completion_draft, completion_index, dismissed = draft, 0, False
                choices = (
                    slash.completions(draft, client.edition)
                    if accounts is None and model_picker is None and not panels.focused
                    else []
                )
            if key == 12:
                force_redraw = True
                continue
            if key == 18:
                store_view()
                return TerminalExit.RELOAD
            if model_picker is not None:
                if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
                    model_picker.move(-1 if key == curses.KEY_UP else 1)
                elif key in (10, 13):
                    try:
                        if result := model_picker.select():
                            finish_picker(result)
                            status = ""
                            model_picker = None
                    except (ValueError, OSError) as error:
                        status = str(error)
                        finish_picker({"outcome": status})
                        model_picker = None
                continue
            if accounts is not None:
                if key in (curses.KEY_UP, curses.KEY_DOWN, 9):
                    account_index = 1 - account_index
                    continue
                if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                    direction = -1 if key == curses.KEY_LEFT else 1
                    action_index = (action_index + direction) % len(
                        subscriptions.ACTIONS
                    )
                    continue
                if key in (10, 13):
                    provider = subscriptions.OPTIONS[account_index][1]
                    action = subscriptions.ACTIONS[action_index]
                    draft = (
                        "/login " + provider
                        if action == "login"
                        else f"/providers set {provider} {action}"
                    )
                    caret = len(draft)
                    accounts = None
                    if action == "login":
                        finish_picker(
                            {
                                "outcome": "Selected "
                                + subscriptions.OPTIONS[account_index][0]
                            }
                        )
                        continue
                    try:
                        outcome = subscriptions.assign(
                            client, draft.partition(" ")[2], profile, profile_revision
                        )
                        draft, caret = "", 0
                        finish_picker({"outcome": outcome})
                        status = ""
                    except JOURNAL_ERRORS as error:
                        status = str(error)
                        finish_picker({"outcome": status})
                    continue
                continue
            if (
                not draft
                and surfaces.approvals.cards
                and isinstance(stroke, str)
                and (message := surfaces.approval_key(stroke)) is not None
            ):
                status = message
                continue
            if not draft and isinstance(stroke, str) and stroke == "v" and surfaces.approvals.cards:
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
                    spelling, spec = choices[completion_index]
                    completing = spelling != draft
                    draft, caret = spelling, len(spelling)
                    if key == 9 or (
                        completing
                        and spec.arguments
                        and not spec.arguments.startswith("[")
                    ):
                        if spec.arguments:
                            draft += " "
                            caret += 1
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
                return
            elif (shown or overlay) and key in (curses.KEY_DOWN, curses.KEY_UP):
                step = 1 if key == curses.KEY_DOWN else -1
                detail_offset = terminal_layout.scroll(detail_offset, visible, view, step)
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
                        return
                    outcome = None
                    old_pending = pending
                    if (
                        command
                        and info is None
                        and command.name not in ("cause", "grade", "constraint")
                    ):
                        overlay, selected = "", 0
                    if command and command.name == "layout":
                        if command.rest == "reload":
                            draft, caret = "", 0
                            store_view()
                            return TerminalExit.RELOAD
                        surfaces.command(command.rest)
                        status = ""
                    elif info is not None:
                        overlay, selected, detail_offset = info, 0, 0
                        status = ""
                    elif command and command.name == "model":
                        model_picker = ModelPicker(
                            client, submit_waking, command.rest, workspace
                        )
                        trace, follow, status = False, True, ""
                    elif command and command.name == "service-tier":
                        model_picker = ServiceTierPicker(
                            client, submit_waking, command.rest, workspace
                        )
                        trace, follow, status = False, True, ""
                    elif command and command.name in ("permissions", "yolo"):
                        mode = "yolo" if command.name == "yolo" else command.rest
                        if mode:
                            status = slash.permissions(
                                client, profile, profile_revision, mode
                            )
                        else:
                            modes = [m for m, _ in slash.permission_modes(client.edition)]
                            current = profile.get("permissions", "manual")
                            permission_index = modes.index(current) if current in modes else 0
                            trace, follow, status = False, True, ""
                    elif command and command.name == "providers":
                        if client.viewer is not None:
                            raise ValueError("Providers requires the owner terminal")
                        if command.rest:
                            outcome = subscriptions.assign(
                                client, command.rest, profile, profile_revision
                            )
                        else:
                            accounts = [
                                submit_waking(check) for _, _, check in subscriptions.OPTIONS
                            ]
                            account_index = action_index = 0
                            trace, follow = False, True
                            status = ""
                    elif command and command.name == "login":
                        if client.viewer is not None:
                            raise ValueError("Login requires the owner terminal")
                        status = subscriptions.synth_login(command.rest)
                    elif command and command.name == "compact":
                        overlay, detail_offset = slash.compact(client, operation), 0
                    elif command and command.name in ("sideagents", "mcp", "subagents"):
                        if command.name == "mcp" and command.rest not in ("", "side"):
                            raise ValueError("Usage: /mcp side")
                        if command.name != "mcp" and command.rest not in (
                            "",
                            "open",
                            "close",
                        ):
                            raise ValueError(f"Usage: /{command.name} [open|close]")
                        group = "subagents" if command.name == "subagents" else "side"
                        if command.rest != "close":
                            panels.open(group)
                        elif panels.group == group:
                            panels.open(None)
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
                            requested = command.rest or ("run-" + uuid4().hex[:12])
                            names = slash.run_names(client)
                            if command.name == "resume" and requested not in names:
                                raise ValueError("Unknown run")
                            if command.name == "new":
                                if requested in names:
                                    raise ValueError("Run already exists")
                                with Client(client.state, requested, client.version) as fresh:
                                    fresh.send("start")
                                    fresh.send("configure", profile=starter())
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
                        if slash_command:
                            # Long operations use the same client entry points as headless requests.
                            command = draft[1:]
                            if command == "skills" or command.startswith("skills "):
                                overlay = str(
                                    operator(client, workspace, command, operation)
                                )
                                detail_offset = 0
                            elif command.startswith("review "):
                                overlay = operator(
                                    client, workspace, command, operation
                                )
                                detail_offset = 0
                            else:
                                if command.partition(" ")[0] in (
                                    "ask",
                                    "edit",
                                    "create",
                                ):
                                    submitted_turn = operation
                                pending = submit_waking(
                                    operator, client, workspace, command, operation
                                )
                                status = "Working…"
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
