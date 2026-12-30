"""Standing approvals (SUB-583): one tool, the agents it covers, a fixed time, and a way to stop it.

The runtime owns the rule: it says on each pending card whether a standing approval may decide
it, holds the ones in force and journals every automatic use (`src/approval_grants.rs`). This
module decodes those answers and words them for the terminal, the Mac app and ACP clients. The
beta's auto-approve mode (`/yolo`, the `!` key) is separate and not decided here.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TypeAlias

from .agent_labels import AGENT_NAMES
from .labels import code_label
from .limits import LIMITS
from .wire import WireError, WireFault, choice, ident, integer, obj, opt_integer, opt_obj, opt_text, texts

__all__ = [
    "AUTO_ALLOW_PROTECTED_ACTIONS",
    "AUTO_ALLOW_PROTECTED_STANDINGS",
    "UNAVAILABLE_CHARGE",
    "Asker",
    "Grant",
    "GrantRule",
    "Holder",
    "Level",
    "NoHolder",
    "Standing",
    "brief_key_label",
    "button_label",
    "cleared_line",
    "covered",
    "grant_line",
    "index_charge",
    "is_auto_allow_protected",
    "key_label",
    "read_asker",
    "read_grant",
    "read_grants",
    "read_persons_alone",
    "read_standing",
    "set_line",
    "standing_note",
    "stop",
    "stop_one",
]


class Standing(StrEnum):
    """Whether a standing approval may decide a card, or why only the owner may."""

    ALLOWED = "allowed"
    SPENDS = "spends"
    LEAVES_DEVICE = "leaves_device"
    CREDENTIAL = "credential"
    USES_KEY = "uses_key"
    CHANGES_AUTHORITY = "changes_authority"
    OUTSIDE_PROJECT = "outside_project"
    EXACT_CONTENT = "exact_content"
    OWNER_REFUSED = "owner_refused"
    OFF_LIMITS = "off_limits"
    # Nobody watches the turn, and it has read private and outside text.
    UNATTENDED = "unattended"
    # No agent with a known place in the run asked for it.
    UNPLACED = "unplaced"
    EDITION_EXCLUDED = "edition_excluded"
    # A runtime older than this field did not say: the choice is not offered.
    UNREPORTED = "unreported"


# What the card has to say for itself. The others are on it already: a cap, the network, the folder.
_NOTES: Mapping[Standing, str] = {
    Standing.CHANGES_AUTHORITY: "Changes what agents may do",
    Standing.CREDENTIAL: "Changes a file with credentials",
    Standing.OUTSIDE_PROJECT: "Writes outside the project",
    Standing.UNATTENDED: "You did not start this turn · It has read private and outside text",
}


def standing_note(standing: Standing) -> str:
    """Why this card is the person's alone, where nothing else on it says so; "" otherwise."""
    return _NOTES.get(standing, "")


# Owner-only actions and standings that beta /auto-allow and batch Allow-all must never answer.
AUTO_ALLOW_PROTECTED_ACTIONS: frozenset[str] = frozenset({
    "security_change",
    "outside_write",
    "expand_capacity",
    "agent_profile",
    "enable_pack",
    "box_agent_launch",
    "thread_link_grant",
    "off_limits_add",
    "hillclimb_launch",
    "swarm_launch",
    "memory_adopt",
    "automation",
    "script_launch",
    "mcp_call",
})

AUTO_ALLOW_PROTECTED_STANDINGS: frozenset[Standing] = frozenset(
    standing for standing in Standing if standing is not Standing.ALLOWED
)


UNAVAILABLE_CHARGE = "Max charge unavailable"
_INDEX_READS = frozenset({"index_prices", "index_sources", "index_search_status", "index_search_result"})


def _distinct(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated card field")
    return fields


def index_charge(card: object) -> str | None:
    """Read the bound call, including older runtimes that reported only LeavesDevice.

    None means no Index purchase. An unreadable call or an unrecognized Index write cannot be approved.
    """
    action = getattr(card, "source_action", None)
    effect = getattr(card, "effect", "")
    if action != "mcp_call" and not (isinstance(effect, str) and effect.startswith(("mcp-call-", "mcp-follow-"))):
        return None
    try:
        body = json.loads(getattr(card, "content", ""), object_pairs_hook=_distinct)
        if not isinstance(body, dict):
            return UNAVAILABLE_CHARGE
        server, tool, args, summary = (body.get(key) for key in ("server", "tool", "arguments", "summary"))
        if not all(isinstance(value, str) and value for value in (server, tool)):
            return UNAVAILABLE_CHARGE
        if not isinstance(args, dict) or not isinstance(summary, dict):
            return UNAVAILABLE_CHARGE
        if summary.get("kind") != "mcp_call" or summary.get("server") != server or summary.get("tool") != tool:
            return UNAVAILABLE_CHARGE
        if server != "synth-index" or tool == "index_cancel":
            return None
        # Only a follow-up can create a read card. The journal supplies the catalog class,
        # and the host rechecks it on delivery. Unknown writes still require a price.
        digest = body.get("catalog_digest")
        if not isinstance(digest, str) or not digest.strip():
            return UNAVAILABLE_CHARGE
        if tool in _INDEX_READS:
            if (isinstance(effect, str) and effect.startswith("mcp-follow-")
                    and body.get("pinned_class") == "read" and "payer" not in summary):
                return None
            return UNAVAILABLE_CHARGE
        if body.get("pinned_class", "write") != "write":
            return UNAVAILABLE_CHARGE
        from .mcp_host.index_payer import read_json

        # A typed unknown payer is an explicit warning. Missing or corrupt data is a refusal.
        read_json(json.dumps(summary.get("payer")))
    except (TypeError, ValueError, RecursionError):
        return UNAVAILABLE_CHARGE
    if tool in {"index_search", "index_read_source"}:
        amount = args.get("price_usd")
    elif tool == "index_deep_start":
        amount = args.get("maximum_charge_usd")
    else:
        return UNAVAILABLE_CHARGE
    if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,6})?", amount):
        return UNAVAILABLE_CHARGE
    return f"Max ${amount}"


def is_auto_allow_protected(card: object) -> bool:
    """True when CARD is an owner-only security card that /auto-allow must leave for the person."""
    if getattr(card, "persons_alone", False):
        return True
    action = getattr(card, "source_action", None)
    if action in AUTO_ALLOW_PROTECTED_ACTIONS or index_charge(card) is not None:
        return True
    standing = getattr(card, "standing", Standing.UNREPORTED)
    if isinstance(standing, str):
        try:
            standing = Standing(standing)
        except ValueError:
            return True
    return standing is not Standing.ALLOWED


def read_standing(entry: Mapping[str, object], at: str) -> Standing:
    """The card's `standing`; an unknown value is a wire error, never a yes."""
    value = opt_text(entry, "standing", at)
    if value is None:
        return Standing.UNREPORTED
    try:
        return Standing(value)
    except ValueError as error:
        raise WireError(WireFault.OUT_OF_RANGE, at) from error


def read_persons_alone(entry: Mapping[str, object], at: str) -> bool:
    """Older runtimes omit this flag. Local checks still protect their cards."""
    value = entry.get("persons_alone", False)
    if type(value) is not bool:
        raise WireError(WireFault.WRONG_TYPE, f"{at}.persons_alone")
    return value


class Level(StrEnum):
    """Where an agent stands in its run."""

    SUBAGENT = "subagent"
    CORE = "core"
    SIDE = "side"


@dataclass(frozen=True, slots=True)
class Holder:
    """The agent that asked for a card, and so holds the approval given on it."""

    agent: str
    level: Level
    # The agents above a subagent, nearest first.
    above: tuple[str, ...]


class NoHolder(StrEnum):
    """Why no agent is named."""

    # A runtime older than the field, or a grant it journaled, did not say.
    UNREPORTED = "unreported"
    # The runtime says that no agent with a known place asked.
    UNPLACED = "unplaced"
    # The beta's approval of everything belongs to no agent.
    EVERY_AGENT = "every_agent"


Asker: TypeAlias = Holder | NoHolder


class _Place(StrEnum):
    AGENT = "agent"
    UNPLACED = "unplaced"


def _read_holder(entry: Mapping[str, object], at: str) -> Holder:
    return Holder(ident(entry, "agent", f"{at}.agent"), Level(choice(entry, "level", f"{at}.level", Level)),
                  tuple(texts(entry, "above", f"{at}.above")))


def read_asker(entry: Mapping[str, object], at: str) -> Asker:
    """Who asked for the pending card ENTRY."""
    asker = opt_obj(entry, "asker", at)
    if asker is None:
        return NoHolder.UNREPORTED
    if _Place(choice(asker, "place", f"{at}.place", _Place)) is _Place.UNPLACED:
        return NoHolder.UNPLACED
    return _read_holder(asker, at)


def covered(asker: Asker) -> str:
    """`scout, planner, Core, side agents`: whom an approval given to ASKER covers, itself first; "" when unnamed."""
    if isinstance(asker, NoHolder):
        return ""
    names = [asker.agent, *asker.above]
    # `src/approval_grants/holder.rs` decides this; it goes on to every side agent from Core only.
    sides = asker.level is Level.CORE or (asker.level is Level.SUBAGENT and "core" in asker.above)
    return ", ".join([*(AGENT_NAMES.get(name, name) for name in names), *(["side agents"] if sides else [])])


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
    holder: Asker

    @property
    def what(self) -> str:
        return tool_name(self.tool) if self.rule is GrantRule.TOOL else "everything"

    @property
    def stop_words(self) -> str:
        """The command that ends this one: `/approvals stop create_file scout`."""
        agent = self.holder.agent if isinstance(self.holder, Holder) else None
        return " ".join(("/approvals stop", *(word for word in (self.tool, agent) if word is not None)))

    def shown(self) -> dict[str, str | int | None]:
        """Plain data for the approvals listing and its JSON."""
        return {"seq": self.seq, "rule": self.rule.value, "effect": self.effect, "tool": self.tool,
                "agent": self.holder.agent if isinstance(self.holder, Holder) else None,
                "expires_at": self.expires_at, "line": grant_line(self), "stop": self.stop_words}


def tool_name(tool: str | None) -> str:
    return "this tool" if tool is None else code_label(tool)


def read_grant(entry: Mapping[str, object], at: str, *, seq: int | None = None) -> Grant:
    """Decode one grant from the runtime, or, with SEQ, from its `approval.grant.set` fact."""
    rule = GrantRule(choice(entry, "rule", f"{at}.rule", GrantRule))
    number = integer(entry, "seq", f"{at}.seq", low=0) if seq is None else seq
    effect = ident(entry, "effect", f"{at}.effect")
    if rule is GrantRule.ALL:
        return Grant(number, rule, effect, None, None, NoHolder.EVERY_AGENT)
    holder = opt_obj(entry, "holder", f"{at}.holder")
    return Grant(number, rule, effect, ident(entry, "tool", f"{at}.tool"),
                 opt_integer(entry, "expires_at", f"{at}.expires_at", low=0),
                 NoHolder.UNREPORTED if holder is None else _read_holder(holder, f"{at}.holder"))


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


def key_label(tool: str | None, asker: Asker = NoHolder.UNREPORTED) -> tuple[str, str]:
    """The card's `t` key, long then short; both say how long it lasts and whom it covers."""
    ends = " · ".join(filter(None, (f"{tool_name(tool)} {_lasts()}", covered(asker))))
    return f"t auto-approve {ends}", f"t auto {ends}"


def brief_key_label(tool: str | None, asker: Asker) -> str:
    """`t auto Create file 1h · scout + 2 above`, where the whole key fits nowhere; "" when nothing is shorter."""
    if not isinstance(asker, Holder) or not asker.above:
        return ""
    name = AGENT_NAMES.get(asker.agent, asker.agent)
    return f"t auto {tool_name(tool)} {_lasts()} · {name} + {len(asker.above)} above"


def button_label(tool: str | None) -> str:
    """The same choice as a button: `Auto-approve Create file 1h`."""
    return f"Auto-approve {tool_name(tool)} {_lasts()}"


Send: TypeAlias = Callable[..., Mapping[str, object]]


def _stopped(grant: Grant) -> str:
    agent = AGENT_NAMES.get(grant.holder.agent, grant.holder.agent) if isinstance(grant.holder, Holder) else ""
    return " · ".join(filter(None, (grant.what, agent)))


def stop_one(send: Send, seq: int) -> str:
    """End the one standing approval that the runtime recorded as SEQ."""
    held = next((grant for grant in read_grants(send("owner_view")) if grant.seq == seq), None)
    if held is None:
        raise ValueError("This approval has already ended")
    send("clear_grants", grant=seq)
    return f"Auto-approval stopped · {_stopped(held)}"


def stop(send: Send, tool: str | None, agent: str | None = None) -> str:
    """End TOOL's standing approvals, only AGENT's when it is named, or every grant when TOOL is None."""
    if tool is None:
        ended = integer(send("clear_grants"), "cleared", "cleared", low=0)
        return "Auto-approval stopped · cards wait for you again" if ended else "No auto-approval was on"
    held = [grant for grant in read_grants(send("owner_view")) if grant.tool == tool
            and (agent is None or (isinstance(grant.holder, Holder) and grant.holder.agent == agent))]
    if not held:
        raise ValueError(f"No standing approval for {' '.join(filter(None, (tool, agent)))} · see /approvals")
    for grant in held:
        send("clear_grants", grant=grant.seq)
    return "Auto-approval stopped · " + " · ".join(dict.fromkeys(_stopped(grant) for grant in held))


def grant_line(grant: Grant) -> str:
    """`Auto-approving Create file until 10:42 PM · Core, side agents`, or the beta's
    `Auto-approving everything this session`."""
    until = "this session" if grant.expires_at is None else f"until {clock(grant.expires_at)}"
    return " · ".join(filter(None, (f"Auto-approving {grant.what} {until}", covered(grant.holder))))


def set_line(grant: Grant) -> str:
    """The conversation row under `Auto-approve`."""
    return f"{grant_line(grant)} · /approvals stop"


_CLEARED = {"restart": "runtime restarted", "expired": "expired", "owner": "stopped"}


def cleared_line(reason: object) -> str:
    """Why auto-approval ended; a reason this version has no words for just ended it."""
    why = _CLEARED.get(str(reason), "ended")
    return f"Off · {why} · cards wait for you again"
