"""Standing approvals (SUB-583): one tool, one run, a fixed time, and a way to stop it.

The runtime owns the rule: it says on each pending card whether a standing approval may decide
it, holds the ones in force and journals every automatic use (`src/approval_grants.rs`). This
module decodes those answers and words them for the terminal, the Mac app and ACP clients. The
beta's auto-approve mode (`/yolo`, the `!` key) is separate and not decided here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .labels import code_label
from .limits import LIMITS
from .wire import WireError, WireFault, choice, ident, integer, obj, opt_integer, opt_text

__all__ = [
    "Grant",
    "GrantRule",
    "Standing",
    "button_label",
    "cleared_line",
    "grant_line",
    "key_label",
    "read_grant",
    "read_grants",
    "read_standing",
    "set_line",
    "stop",
]


class Standing(StrEnum):
    """Whether a standing approval may decide a card, or why only the owner may."""

    ALLOWED = "allowed"
    SPENDS = "spends"
    LEAVES_DEVICE = "leaves_device"
    CREDENTIAL = "credential"
    CHANGES_AUTHORITY = "changes_authority"
    EXACT_CONTENT = "exact_content"
    OWNER_REFUSED = "owner_refused"
    EDITION_EXCLUDED = "edition_excluded"
    # A runtime older than this field did not say: the choice is not offered.
    UNREPORTED = "unreported"


def read_standing(entry: Mapping[str, object], at: str) -> Standing:
    """The card's `standing`; an unknown value is a wire error, never a yes."""
    value = opt_text(entry, "standing", at)
    if value is None:
        return Standing.UNREPORTED
    try:
        return Standing(value)
    except ValueError as error:
        raise WireError(WireFault.OUT_OF_RANGE, at) from error


class GrantRule(StrEnum):
    TOOL = "tool"
    # The beta's auto-approve mode.
    ALL = "all"


@dataclass(frozen=True, slots=True)
class Grant:
    """One approval rule in force. `tool` belongs to `TOOL`, `expires_at` is in Unix seconds.

    Without `expires_at` it lasts until the runtime stops: the beta's `ALL`, and the per-tool
    grants journaled before SUB-583.
    """

    seq: int
    rule: GrantRule
    # The card whose approval set it.
    effect: str
    tool: str | None
    expires_at: int | None

    @property
    def what(self) -> str:
        return tool_name(self.tool) if self.rule is GrantRule.TOOL else "everything"

    def shown(self) -> dict[str, str | int | None]:
        """Plain data for the approvals listing and its JSON."""
        return {"seq": self.seq, "rule": self.rule.value, "effect": self.effect, "tool": self.tool,
                "expires_at": self.expires_at, "line": grant_line(self)}


def tool_name(tool: str | None) -> str:
    return "this tool" if tool is None else code_label(tool)


def read_grant(entry: Mapping[str, object], at: str, *, seq: int | None = None) -> Grant:
    """Decode one grant from the runtime, or, with SEQ, from its `approval.grant.set` fact."""
    rule = GrantRule(choice(entry, "rule", f"{at}.rule", GrantRule))
    number = integer(entry, "seq", f"{at}.seq", low=0) if seq is None else seq
    effect = ident(entry, "effect", f"{at}.effect")
    if rule is GrantRule.ALL:
        return Grant(number, rule, effect, None, None)
    return Grant(number, rule, effect, ident(entry, "tool", f"{at}.tool"),
                 opt_integer(entry, "expires_at", f"{at}.expires_at", low=0))


def read_grants(view: Mapping[str, object]) -> list[Grant]:
    """The grants in force; a runtime older than the field holds none."""
    entries = view.get("approval_grants")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise WireError(WireFault.WRONG_TYPE, "approval_grants")
    return [read_grant(obj({"grant": entry}, "grant", at := f"approval_grants.{index}"), at)
            for index, entry in enumerate(entries)]


def clock(expires_at: int) -> str:
    return datetime.fromtimestamp(expires_at).astimezone().strftime("%I:%M %p").lstrip("0")


def _lasts() -> str:
    minutes = LIMITS.standing_approval_seconds // 60
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def key_label(tool: str | None) -> tuple[str, str]:
    """The card's `t` key, long then short; both say how long it lasts."""
    return f"t auto-approve {tool_name(tool)} {_lasts()}", f"t auto {tool_name(tool)} {_lasts()}"


def button_label(tool: str | None) -> str:
    """The same choice as a button: `Auto-approve Create file 1h`."""
    return f"Auto-approve {tool_name(tool)} {_lasts()}"


def stop(send: Callable[..., Mapping[str, object]], tool: str | None) -> str:
    """End TOOL's standing approval, or every grant when TOOL is None."""
    if tool is None:
        ended = integer(send("clear_grants"), "cleared", "cleared", low=0)
        return "Auto-approval stopped · cards wait for you again" if ended else "No auto-approval was on"
    held = next((grant for grant in read_grants(send("owner_view")) if grant.tool == tool), None)
    if held is None:
        raise ValueError(f"No standing approval for {tool} · see /approvals")
    send("clear_grants", grant=held.seq)
    return f"Auto-approval stopped · {tool_name(tool)}"


def grant_line(grant: Grant) -> str:
    """`Auto-approving Create file until 10:42 PM`, or the beta's `Auto-approving everything this session`."""
    until = "this session" if grant.expires_at is None else f"until {clock(grant.expires_at)}"
    return f"Auto-approving {grant.what} {until}"


def set_line(grant: Grant) -> str:
    """The conversation row under `Auto-approve`."""
    return f"{grant_line(grant)} · /approvals stop"


_CLEARED = {"restart": "runtime restarted", "expired": "expired", "owner": "stopped"}


def cleared_line(reason: object) -> str:
    """Why auto-approval ended; a reason this version has no words for just ended it."""
    why = _CLEARED.get(str(reason), "ended")
    return f"Off · {why} · cards wait for you again"
