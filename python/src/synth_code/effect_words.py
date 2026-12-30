"""What became of a proposed change, in the words both clients show: `Created checker.md · You approved`.

The runtime calls every proposal an effect and names its action, its end and who let it through by code. The rows
stand on those typed values; nothing reads the words back.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from .labels import known_refusal, plain_sentence
from .renderer_events import EventKind

__all__ = [
    "ACTION_WORDS", "AUTOMATION_WORDS", "DENIED_BECAUSE", "TURN_CANCELLED", "ActionWords", "Approver", "EffectAction",
    "EffectEnd", "EffectWords", "approver_words", "effect_action",
]


class EffectAction(StrEnum):
    """What a proposal does (`Action`, `src/files.rs`)."""

    CREATE = "create"
    REPLACE = "replace"
    COUNT_BYTES = "count_bytes"
    READ_EXTERNAL = "read_external"
    HILLCLIMB_LAUNCH = "hillclimb_launch"
    GLYPH_MOUNT = "glyph_mount"
    WORKSPACE_EVALUATE = "workspace_evaluate"
    WORKSPACE_COMPARE = "workspace_compare"
    ENABLE_PACK = "enable_pack"
    AGENT_PROFILE = "agent_profile"
    MONITOR_PROBE = "monitor_probe"
    AUTOMATION = "automation"
    MEMORY_ADOPT = "memory_adopt"
    MCP_CALL = "mcp_call"
    PLUGIN_READ = "plugin_read"
    SCRIPT_LAUNCH = "script_launch"
    COMMAND_RUN = "command_run"
    SWARM_LAUNCH = "swarm_launch"
    EXPAND_CAPACITY = "expand_capacity"
    BOX_AGENT_LAUNCH = "box_agent_launch"
    SECURITY_CHANGE = "security_change"
    OUTSIDE_WRITE = "outside_write"


@dataclass(frozen=True, slots=True)
class ActionWords:
    verb: str
    done: str
    # What it acts on. "" names the proposal's own file: a runtime file name names nothing.
    thing: str = ""

    @property
    def request(self) -> str:
        """The proposal before its end: `Open Glyph panel`."""
        return f"{self.verb} {self.thing}".rstrip()


ACTION_WORDS: Mapping[EffectAction, ActionWords] = MappingProxyType({
    EffectAction.CREATE: ActionWords("Create", "Created"),
    # `Replaced · FILE` is a proposal that a newer one replaced.
    EffectAction.REPLACE: ActionWords("Change", "Changed"),
    EffectAction.COUNT_BYTES: ActionWords("Measure", "Measured"),
    EffectAction.READ_EXTERNAL: ActionWords("Read", "Read"),
    EffectAction.HILLCLIMB_LAUNCH: ActionWords("Launch", "Launched", "Hillclimb run"),
    EffectAction.GLYPH_MOUNT: ActionWords("Open", "Opened", "Glyph panel"),
    EffectAction.WORKSPACE_EVALUATE: ActionWords("Evaluate", "Evaluated", "policy"),
    EffectAction.WORKSPACE_COMPARE: ActionWords("Compare", "Compared", "policies"),
    EffectAction.ENABLE_PACK: ActionWords("Enable", "Enabled", "pack"),
    EffectAction.AGENT_PROFILE: ActionWords("Change", "Changed", "agent settings"),
    EffectAction.MONITOR_PROBE: ActionWords("Set up", "Set up", "check"),
    EffectAction.AUTOMATION: ActionWords("Change", "Changed", "automation"),
    EffectAction.MEMORY_ADOPT: ActionWords("Save", "Saved", "memory"),
    EffectAction.MCP_CALL: ActionWords("Call", "Called", "MCP tool"),
    EffectAction.PLUGIN_READ: ActionWords("Read", "Read", "extension file"),
    EffectAction.SCRIPT_LAUNCH: ActionWords("Run", "Started", "script"),
    EffectAction.COMMAND_RUN: ActionWords("Run", "Started", "command"),
    EffectAction.SWARM_LAUNCH: ActionWords("Launch", "Launched", "swarm"),
    EffectAction.EXPAND_CAPACITY: ActionWords("Expand", "Expanded", "subagent capacity"),
    EffectAction.BOX_AGENT_LAUNCH: ActionWords("Launch", "Launched", "boxed agent"),
    EffectAction.SECURITY_CHANGE: ActionWords("Change", "Changed", "security"),
    EffectAction.OUTSIDE_WRITE: ActionWords("Send", "Sent", "to GitHub"),
})
# One proposal carries every change to an automation; the call that made it says which (`temper_automation`).
AUTOMATION_WORDS: Mapping[str, ActionWords] = MappingProxyType({
    "deploy": ActionWords("Add", "Added", "automation"),
    "revise": ActionWords("Change", "Changed", "automation"),
    "pause": ActionWords("Pause", "Paused", "automation"),
    "resume": ActionWords("Resume", "Resumed", "automation"),
    "remove": ActionWords("Remove", "Removed", "automation"),
})
# The facts of an automation that start its commands. Each command's proposal names its fact as the cause.
_AUTOMATION_FACTS: Final = frozenset({"automation.changed", "automation.transitioned"})
# A proposal of an older runtime that did not say whether the file was new.
_WRITE: Final = ActionWords("Write", "Wrote")
# The file name the runtime gives a proposal that is not a file: `<action>-<hex>.json`.
_RUNTIME_FILE: Final = re.compile(r"([a-z]+(?:-[a-z]+)*)-[0-9a-f]{16,64}\.json")
# What the owner asked of a connected tool on a card: `mcp-follow-<hex>-<attempt>.json`.
_FOLLOW_FILE: Final = re.compile(r"mcp-follow-[0-9a-f]{16,64}-\d+\.json")


def effect_action(action: object, target: str) -> EffectAction | None:
    """The action a proposal names, else the one its runtime file name gives away. None for a plain file."""
    if action in ACTION_WORDS:
        return EffectAction(action)
    if _FOLLOW_FILE.fullmatch(target):
        return EffectAction.MCP_CALL
    named = _RUNTIME_FILE.fullmatch(target)
    key = named[1].replace("-", "_") if named else None
    return EffectAction(key) if key in ACTION_WORDS else None


class Approver(StrEnum):
    """Who let a proposal through (`Decider`, `src/effect_delivery/decider.rs`)."""

    LOCAL_OWNER = "local_owner"
    OWNER = "owner"
    SESSION_GRANT = "session_grant"
    REVIEWER = "auto_approve"
    AUTOMATION = "approved_automation"
    YOLO = "yolo_policy"
    READ_ONLY = "read_only_command"
    RUNTIME = "runtime"


_APPROVED_BY: Mapping[Approver, str] = MappingProxyType({
    Approver.LOCAL_OWNER: "You approved",
    Approver.OWNER: "You approved",
    Approver.SESSION_GRANT: "Always allowed",
    Approver.REVIEWER: "Reviewer allowed",
    Approver.AUTOMATION: "Automation you approved",
    Approver.YOLO: "Approved automatically",
    Approver.READ_ONLY: "Only reads",
    Approver.RUNTIME: "Approved automatically",
})


def approver_words(actor: object) -> str:
    """Who approved, for the end of a line; "" for an actor only a newer runtime knows. No actor is the owner."""
    if not actor:
        return _APPROVED_BY[Approver.LOCAL_OWNER]
    return _APPROVED_BY[Approver(actor)] if actor in _APPROVED_BY else ""


# Why the runtime denied a proposal in the owner's place.
DENIED_BECAUSE: Mapping[str, str] = MappingProxyType({
    "digest_changed": "preview changed", "scope_mismatch": "outside approval scope", "budget_exceeded": "spending limit reached",
    "expired": "approval expired", "policy_denied": "blocked by policy",
})
TURN_CANCELLED: Final = "turn cancelled"


def _denier_words(data: Mapping[str, object]) -> str:
    """Who or what stopped a proposal, for the end of a line: `You denied`."""
    if data.get("cancelled_by"):
        plugin = data.get("plugin")
        return f"{plugin} access revoked" if plugin else TURN_CANCELLED.capitalize()
    if (reason := DENIED_BECAUSE.get(str(data.get("reason")))) is not None:
        return f"Denied · {reason}"
    return "You denied" if data.get("actor") in (None, "", Approver.LOCAL_OWNER, Approver.OWNER) else "Denied"


class EffectEnd(StrEnum):
    DONE = "done"
    NOT_DONE = "not_done"
    NOT_CONFIRMED = "not_confirmed"
    # The delivery is proved not to have happened: the approval still stands.
    APPROVED = "approved"
    DENIED = "denied"
    # The owner put it off: no denial.
    DEFERRED = "deferred"

    @classmethod
    def of(cls, kind: object, data: Mapping[str, object]) -> EffectEnd | None:
        """The end KIND records, or None for an event that ends nothing."""
        if kind == EventKind.EFFECT_RECONCILED:
            return _RECONCILED.get(data.get("result"), cls.NOT_CONFIRMED)
        return _ENDS.get(kind)


_ENDS: Final = {
    EventKind.EFFECT_SUCCEEDED: EffectEnd.DONE,
    EventKind.EFFECT_REFUSED: EffectEnd.NOT_DONE,
    EventKind.EFFECT_IN_DOUBT: EffectEnd.NOT_CONFIRMED,
}
_RECONCILED: Final = {
    "succeeded": EffectEnd.DONE, "refused": EffectEnd.NOT_DONE, "definitely_absent": EffectEnd.APPROVED,
}
# Words that name the program and not what it met: its own sentence follows.
_CAUSE_SAYS_MORE: Final = frozenset({
    "workspace_evaluator_refused", "hillclimb_preflight_refused", "plugin_backend_refused", "glyph_feed_exited",
})


_PYTHON_RANGE: Final = re.compile(r">=\s*(3\.\d+)(?:\.\d+)?(?:\s*,\s*<\s*3\.(\d+))?")


def _python_missing(needed: object) -> str | None:
    """Which Python an extension asked for and did not get: `>=3.12,<3.13` says `Python 3.12 not found`."""
    found = _PYTHON_RANGE.fullmatch(needed.strip()) if isinstance(needed, str) else None
    if found is None:
        return None
    lowest, above = found.groups()
    if above is None:
        return f"Python {lowest} or later not found on this computer"
    last = f"3.{int(above) - 1}"
    named = lowest if last == lowest else f"{lowest} to {last}"
    return f"Python {named} not found on this computer"


def _why(data: Mapping[str, object]) -> str:
    """The reason of a refusal in words. A code without words stays in the details."""
    refusal, detail = data.get("refusal"), data.get("detail")
    code, cause = (refusal.get("code"), refusal.get("cause")) if isinstance(refusal, Mapping) else (detail, None)
    if code == "plugin_python_unavailable" and (missing := _python_missing(cause)) is not None:
        return missing
    words = known_refusal(code) if isinstance(code, str) else None
    return " · ".join(filter(None, (words, plain_sentence(cause) if isinstance(cause, str) and (words is None or code in _CAUSE_SAYS_MORE) else "")))


class EffectWords:
    """Remembers what each proposal does and who approved it, for the line its end is told with."""

    def __init__(self) -> None:
        self._actions: dict[str, EffectAction] = {}
        self._approvers: dict[str, object] = {}
        self._automation_changes: dict[str, ActionWords] = {}
        self._labels: dict[int, str] = {}
        self._started_by: dict[str, str] = {}

    def observe(self, event: Mapping, call: str | None = None) -> None:
        """Take one event. CALL is what the turn's open automation call asked for."""
        kind, data = event.get("kind"), event.get("payload") or {}
        if kind in _AUTOMATION_FACTS and isinstance(label := data.get("label"), str) and label:
            self._labels[event.get("seq")] = label
        effect = data.get("effect")
        if not isinstance(effect, str):
            return
        if kind == EventKind.EFFECT_PROPOSED:
            if (label := self._labels.get(event.get("cause"))) is not None:
                self._started_by[effect] = label
            if data.get("action") == EffectAction.AUTOMATION and call in AUTOMATION_WORDS:
                self._automation_changes[effect] = AUTOMATION_WORDS[call]
        if kind == EventKind.EFFECT_APPROVED:
            self._approvers[effect] = data.get("actor")
        if kind in (EventKind.EFFECT_PROPOSED, EventKind.EFFECT_APPROVED) and effect not in self._actions:
            target = data.get("target") or data.get("path")
            named = effect_action(data.get("action"), target if isinstance(target, str) else f"{effect}.json")
            if named is not None:
                self._actions[effect] = named

    def request(self, effect: object) -> str | None:
        """`Add automation` for a change to an automation whose call is known."""
        words = self._automation_changes.get(effect) if isinstance(effect, str) else None
        return None if words is None else words.request

    def automation(self, effect: object) -> str | None:
        """The name of the automation that started EFFECT."""
        return self._started_by.get(effect) if isinstance(effect, str) else None

    def _approver(self, effect: str) -> str:
        """Who let EFFECT through; "" when its approval is not in view."""
        if effect not in self._approvers:
            return ""
        by = self._approvers[effect]
        return f"By {self._started_by[effect]}" if by == Approver.AUTOMATION and effect in self._started_by else approver_words(by)

    def line(self, effect: str, end: EffectEnd, target: str | None, data: Mapping[str, object],
             read: tuple[str, ...] = ()) -> str:
        """`Created checker.md · You approved`. TARGET is None when its proposal is not in view; READ is an
        extension read's package and file."""
        action = self._actions.get(effect)
        words = self._automation_changes.get(effect) or (_WRITE if action is None else ACTION_WORDS[action])
        thing, package = words.thing or target or "file", ""
        if len(read) == 2:
            package, thing = read
        match end:
            case EffectEnd.DONE:
                parts = (f"{words.done} {thing}", package, self._approver(effect))
            case EffectEnd.APPROVED:
                parts = (f"{words.verb} {thing}", package, self._approver(effect) or "Approved")
            case EffectEnd.DENIED:
                parts = (f"{words.verb} {thing}", package, _denier_words(data))
            case EffectEnd.DEFERRED:
                parts = (f"{words.verb} {thing}", package, "Later")
            case EffectEnd.NOT_DONE:
                parts = (f"Could not {words.verb.lower()} {thing}", package, _why(data))
            case _:
                parts = (f"{words.verb} {thing}", package, "Not confirmed")
        return " · ".join(filter(None, parts))
