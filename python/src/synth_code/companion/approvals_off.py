"""While nobody is asked: the modes in which the app says so, and the one way back to asking.

Two modes approve without a person. `!` on a card, and YOLO on the Mac's card, approve everything until the runtime
stops. `/permissions yolo` lets Core write and run commands in the workspace, and is kept with the run. An approval
that stands for one tool and one hour is neither: every other request is still asked.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import standing_approvals
from ..permission_mode import PermissionMode, current
from ..standing_approvals import GrantRule

__all__ = ["approvals_off", "ask_again", "mode"]


def _everything(owner: Mapping[str, Any]) -> list[standing_approvals.Grant]:
    return [grant for grant in standing_approvals.read_grants(owner) if grant.rule is GrantRule.ALL]


def mode(owner: Mapping[str, Any]) -> PermissionMode:
    return PermissionMode.YOLO if _everything(owner) else current(dict(owner["profile"]))


def approvals_off(owner: Mapping[str, Any], revision: str) -> dict[str, str] | None:
    """What approves without a person now, and the REVISION that asking again names; None while the person is asked."""
    lines = [standing_approvals.grant_line(grant) for grant in _everything(owner)]
    if current(dict(owner["profile"])) is PermissionMode.YOLO:
        lines.append("Core writes and runs commands in the workspace")
    return {"line": " · ".join(dict.fromkeys(lines)), "revision": revision} if lines else None


def ask_again(client: Any, owner: Mapping[str, Any]) -> str:
    """End both modes. The runtime changes the run's own mode only between turns, and its refusal is raised."""
    from .. import slash

    for grant in _everything(owner):
        client.send("clear_grants", grant=grant.seq)
    if current(dict(owner["profile"])) is PermissionMode.YOLO:
        slash.permissions(client, owner["profile"], owner["profile_revision"], PermissionMode.MANUAL)
    return "Permissions · " + PermissionMode.MANUAL.title
