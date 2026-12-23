"""The letters that change an automation in the F4 panel. A letter asks; Enter makes the change.

While the message box is empty the open panel has the keys, so the first letter of a message lands
here. The letter after it shows that a message has begun: both go to the message box.
"""

from __future__ import annotations

import curses
from dataclasses import dataclass
from typing import Final

from .agent_panels import AgentPanelView
from .automation_model import AutomationAction
from .terminal_agent_keys import AgentKeyOutcome
from .terminal_automations import CONTROL_KEYS, AutomationControlOutcome, AutomationsPane, SendControl

__all__ = ("AutomationKeys",)

_ENTER: Final = (10, 13)
# Controls whose notice says how the automation stands from then on.
_STANDINGS: Final = frozenset({AutomationAction.PAUSE, AutomationAction.RESUME})


@dataclass(slots=True)
class AutomationKeys:
    asked: str = ""
    made: AutomationControlOutcome | None = None

    def standing(self, status: str, pane: AutomationsPane) -> str:
        """STATUS, without this panel's own `Paused` once another client resumed the automation, or the reverse."""
        if (made := self.made) is None or status != made.notice:
            return status
        detail = None if pane.view is None or made.automation_id is None else pane.view.detail(made.automation_id)
        again = None if detail is None or made.action is None else detail.control(made.action)
        return "" if again is not None and again.allowed else status

    def press(self, key: int | str, panels: AgentPanelView, send: SendControl) -> AgentKeyOutcome | None:
        """What KEY did, or `None` for a key this panel does not own."""
        asked, self.asked = self.asked, ""
        if not panels.focused or panels.group != "automations":
            return None
        if asked and key in _ENTER:
            return self._make(panels, asked, send)
        if asked and isinstance(key, str):
            panels.focused = False
            return AgentKeyOutcome(draft=asked + key)
        if key == curses.KEY_DC:
            return self._make(panels, key, send)
        if not isinstance(key, str) or key not in CONTROL_KEYS:
            return None
        offered = panels.automations.offered(key)
        if isinstance(offered, AutomationControlOutcome):
            return AgentKeyOutcome(offered.notice)
        self.asked = key
        return AgentKeyOutcome(f"{offered.question} · Enter")

    def _make(self, panels: AgentPanelView, key: int | str, send: SendControl) -> AgentKeyOutcome:
        outcome = panels.handle_automation_key(key, on_control=send)
        self.made = outcome if outcome.allowed and outcome.action in _STANDINGS else None
        return AgentKeyOutcome(outcome.notice)
