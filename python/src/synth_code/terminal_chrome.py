"""Project the empty conversation and notices from current terminal state."""

from __future__ import annotations

from .cells import cell_width, fit_cells, sanitize_text
from .render_types import Row

__all__ = [
    "CLEARS_DRAFT", "WORKING", "approval_notice", "asked_notice", "command_line", "welcome_rows", "working_agent",
]

WORKING = "Working…"
CLEARS_DRAFT = "Ctrl+C clears the draft"


def asked_notice(status, draft):
    """What the foot of the screen says of a command. `Working…` is no notice: `command_line` places it.
    The key that clears the DRAFT goes with the draft."""
    return "" if status == WORKING or (status == CLEARS_DRAFT and not draft) else status


def command_line(status, working):
    """`Working…` stands where the line of work comes, above the composer, until a turn is WORKING and says it."""
    return WORKING if status == WORKING and not working else ""


def working_agent(live, turn):
    """The side agent that runs TURN; "" for Core, whose work the working line shows unnamed."""
    role = live.active[turn]["role"] if turn in live.active else "core"
    if role == "core":
        return ""
    from .conversation import side_agent_name

    return side_agent_name(role)


def approval_notice(queue, status):
    """The card, the footer and the talk already say what waits or was decided: no further line for it."""
    card = queue.focused
    if queue.deciding is not None:
        return ""
    if card is not None:
        from .approvals import DeliveryPhase
        from .turn_status import TurnStatusKind

        if card.fault is None and card.phase == DeliveryPhase.DISPATCHING.value:
            return ""
        if status.kind is TurnStatusKind.AWAITING_APPROVAL and card.asks_owner:
            return ""
    return queue.status


def welcome_rows(profile, workspace, model, health, width: int, capacity: int) -> list[Row]:
    """Project the empty conversation from the same snapshot as the footer and F2."""
    if not profile or capacity < 4 or width < 28:
        return []
    from .agent_accounts import by_provider

    total, blocked, signed_out = health
    account = by_provider(profile["core"])
    provider = account.label if account else profile["core"]
    fields = [("Model", model or profile["core"], "/model"),
              ("Workspace", str(workspace), ""),
              ("Provider", provider, "/providers")]
    if total:
        fields.append(("Agents", f"{total - blocked} of {total} available", "/agents"))
    rows = []
    for label, value, command in fields:
        span = min(84, width) - 12
        suffix = command if width >= 44 else ""
        room = span - len(suffix) - bool(suffix)
        text = sanitize_text(value)
        if label == "Workspace" and cell_width(text) > room:
            text = "…" + fit_cells(text[::-1], room - 1)[::-1]
        else:
            text = fit_cells(text, room)
        rows.append(Row("muted", f"{label:<11}{text}" + " " * (room - cell_width(text) + 1) + suffix))
    if blocked:
        noun = "agent" if blocked == 1 else "agents"
        need = "sign-in" if signed_out == blocked else "attention"
        verb = "needs" if blocked == 1 else "need"
        if capacity > len(rows) + 1:
            rows.append(Row("muted", ""))
        if capacity == len(rows):
            rows.pop()
        notice = f"{blocked} side {noun} {verb} {need} · F2"
        if cell_width(notice) > width:
            notice = f"{blocked} {verb} {need} · F2"
        rows.append(Row("agent-warning", notice))
    return rows
