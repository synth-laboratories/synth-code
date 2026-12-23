"""The panel server's side of `outside_panels`: publish after each call, and follow what happens between calls.

A person answers a card, or a program ends, without a call of the agent. The watch notices that and publishes, so
the panel appears and changes by itself.
"""
from __future__ import annotations

import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .client import Client
from .limits import LIMITS
from .outside_panels import screen
from .panel_mux_runner import PanelMuxError, PanelRecord, SupervisedPanelManager
from .surface_runtime import refresh_session_panels, session_panel_directory

__all__ = ("PanelServer",)


@dataclass(slots=True)
class PanelServer:
    """One outside agent's panels while its MCP server runs."""

    client: Client
    manager: SupervisedPanelManager
    _seen: list[dict[str, object]] = field(default_factory=list)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def published(self, panel: dict[str, object]) -> dict[str, object]:
        """The agent's own record, with the word for what the person has of it now."""
        self._watch()
        return {**panel, "screen": screen(self._publish(), PanelRecord.from_dict(panel)).value}

    def _publish(self) -> Path | None:
        """The session's graph after a refresh, or None when no session has written here: then nothing draws panels."""
        if not (self.client.state / "journal.sqlite").is_file():
            return None
        binding = self.client.companion("status")
        refresh_session_panels(self.client, binding)
        return session_panel_directory(self.client, binding) / "graph.json"

    def _watch(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._follow, name="outside-panels", daemon=True)
            self._thread.start()

    def _follow(self) -> None:
        while not self._stop.wait(LIMITS.outside_panel_watch_seconds):
            try:
                self.look()
            except (OSError, EOFError, PanelMuxError, ValueError, RuntimeError) as error:
                # The next look tries again, and the agent's next call gets the same error itself.
                print(f"outside_panels_not_published: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    def look(self) -> bool:
        """Publish once when a program was answered, started or ended since the last look."""
        rows = self.manager.list_panels()
        if rows == self._seen:
            return False
        self._publish()
        self._seen = rows
        return True

    def close(self) -> None:
        """The agent has left: its programs stop and its panels go."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(LIMITS.panel_forward_exit_seconds)
        self.manager.close_all()
        self._publish()
