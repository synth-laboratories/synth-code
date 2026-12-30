"""What the owner does from the Mac app about an agent's unfinished work.

Resume its paused provider, resume its blocked check, or send a message again that was lost, or whose
answer was. A question to Core whose turn failed is sent again by the terminal's own rule.

Signing in and granting access are the account sheet's and the Plugins view's own work.
"""

from __future__ import annotations

from collections.abc import Mapping, Set
from typing import Any

from ..agent_incidents import resumable_providers
from ..unanswered import UnansweredJournal
from ..unfinished_work import resend, resume_work

__all__ = ["RECOVERY_ACTIONS", "recover"]

RECOVERY_ACTIONS = frozenset({"desktop-provider-resume", "desktop-work-resume", "desktop-agent-resend",
                              "desktop-ask-again"})
_HEX = frozenset("0123456789abcdef")


def recover(client, owner: Mapping[str, Any], targets: Set[str], unanswered: UnansweredJournal, action: str,
            args: Mapping[str, Any]) -> dict[str, Any]:
    """Run one of `RECOVERY_ACTIONS`. `targets` are the side agents of this run; `unanswered` is Core's journal."""
    match action, dict(args):
        case "desktop-provider-resume", {"epoch": _, "provider": str(provider), **rest} if not rest:
            return _resume(client, owner, provider)
        case "desktop-work-resume", {"epoch": _, **rest} if not rest:
            # The runtime has one switch for every paused or blocked check of the run.
            if not client.send("resume")["resumed"]:
                raise ValueError("nothing_to_resume")
            return {"status": ""}
        case "desktop-agent-resend", {
            "epoch": _, "role": str(role), "input": str(lost), "operation": str(operation), **rest
        } if not rest and _identifier(lost) and _identifier(operation) and lost != operation:
            if role not in targets:
                raise ValueError("side_agent_unavailable")
            resend(client, role, lost, operation)
            return {"status": ""}
        case "desktop-ask-again", {"epoch": _, "input": str(question), **rest} if not rest and _identifier(question):
            unanswered.ask_again(owner["cursor"], question)
            return {"status": ""}
    raise ValueError("invalid_desktop_action")


def _identifier(value: str) -> bool:
    return len(value) == 32 and set(value) <= _HEX


def _resume(client, owner: Mapping[str, Any], provider: str) -> dict[str, Any]:
    if provider not in resumable_providers(owner.get("provider_pauses") or ()):
        raise ValueError("provider_not_paused")
    resume_work(client, (provider,))
    return {"status": ""}
