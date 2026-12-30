"""Start the owner history read before importing terminal renderers."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from contextlib import nullcontext

from .panel_request import panel_requests
from .terminal_ground import begin_ground
from .view import TerminalInput

__all__ = ["terminal"]


def terminal(
    screen, client, saved, save, workspace=None, *,
    prompt=None, development=False, after_first_paint=None,
    trial_environ: Mapping[str, str], rex_server: str | None = None, attached: bool = False,
    reload_program: str | None = None,
):
    inp = TerminalInput(sys.stdin.fileno())
    if client.viewer is None:
        client.terminal_policy = saved.get("agent_ui", "on")
    try:
        with panel_requests(client) as take_panel_request:
            if (fd := take_panel_request.wake_fd) is not None:
                inp.external_wake = (fd,)
            # The bounded subscription queues history in order while renderers load.
            # Rex hooks start after the first paint, so Rex panes also overlap subscribe.
            # Viewers keep their own subscription path.
            early = attached and client.viewer is None
            with (client.subscribe(wake=inp.wake, with_history=True) if early else nullcontext()) as stream:
                finish_ground = begin_ground(inp)
                from .terminal import _terminal, terminal_layout

                return _terminal(
                    screen, client, saved, save, workspace, take_panel_request, inp, prompt,
                    terminal_layout.header_version(development=development), after_first_paint,
                    trial_environ=trial_environ, rex_server=rex_server, attached=attached, ground=finish_ground(),
                    reload_program=reload_program, take_draft=take_panel_request.take_draft, opening_stream=stream,
                )
    finally:
        client.terminal_policy = None
        inp.close()
