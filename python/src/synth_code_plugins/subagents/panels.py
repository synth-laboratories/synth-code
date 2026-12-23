"""Side-agent panels from ``panel_update`` facts (SYN-6428), rendered within the pane width.

``panel.updated`` mounts, revises or retires a panel; ``panel.stale`` badges it
"data stalled" and ``panel.fresh`` clears the badge. Rows are ``(style, text)`` and
never exceed the width they were rendered for.
"""

from __future__ import annotations

from dataclasses import dataclass

from synth_code.labels import code_label
from synth_code.view import fit_cells

STALLED = "data stalled"
_HEADING = "Panels"
_BADGE = f" · {STALLED}"
_INDENT = "  "


@dataclass
class SidePanel:
    panel_id: str
    source: str
    view: str
    stalled: bool = False
    title: str = ""

    @property
    def name(self) -> str:
        """The panel's display name: its title, else its id in words (`live-open-reviews` → `Open reviews`).

        Never the registered source or view id (qft39 showed `queue-e1d342f0…/queue`).
        """
        if self.title:
            return self.title
        stem = self.panel_id.removeprefix("live-").removeprefix("live_")
        return code_label(stem or self.panel_id)


def _fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    fitted = fit_cells(text, width)
    return fitted if fitted == text else fit_cells(fitted, width - 1) + "…"


class SidePanels:
    """The live side-agent panels, keyed by panel id in mount order."""

    def __init__(self) -> None:
        self.panels: dict[str, SidePanel] = {}

    def observe(self, kind: str, data: dict) -> bool:
        """Fold one fact; returns whether it was a panel fact."""
        if kind == "panel.updated":
            panel_id = data["panel_id"]
            if data["op"] == "retired":
                self.panels.pop(panel_id, None)
            else:
                spec = data["view_spec"]
                title = data.get("title") or (spec.get("title") if isinstance(spec, dict) else None)
                self.panels[panel_id] = SidePanel(
                    panel_id, data["source"], spec["view"],
                    title=title.strip() if isinstance(title, str) else "",
                )
        elif kind in {"panel.stale", "panel.fresh"}:
            if panel := self.panels.get(data["panel_id"]):
                panel.stalled = kind == "panel.stale"
        else:
            return False
        return True

    def rows(self, width: int) -> list[tuple[str, str]]:
        """One heading plus one row per panel; the badge is kept whole when the name is cut."""
        if not self.panels:
            return []
        rows = [("muted", _fit(_HEADING, width))]
        for panel in self.panels.values():
            label = panel.name
            if panel.stalled:
                room = width - len(_INDENT) - len(_BADGE)
                if room > 0:
                    rows.append(("error", _INDENT + _fit(label, room) + _BADGE))
                else:
                    rows.append(("error", _fit(STALLED, width)))
            else:
                rows.append(("detail", _fit(_INDENT + label, width)))
        return rows
