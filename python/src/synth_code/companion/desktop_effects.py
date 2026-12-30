"""Human labels for effects on the desktop wire: action, target and access.

The Mac app shows these on the pending-approval card and on decision rows, so it
never has to show an effect id or an internal temp filename as a label.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from ..approvals import local_clock
from ..effect_words import ACTION_WORDS, EffectAction, effect_action

_TRACK_LIMIT = 256
# A runtime file name for a proposal that is not a file. An action only a newer runtime knows has one too.
_SYNTHETIC = re.compile(r"[a-z]+(?:-[a-z]+)*-[0-9a-f]{16,64}(?:-\d+)?\.json")


class Access(Enum):
    READ = "Read only"
    WRITE = "Write"
    RUN = "Run"
    SPEND = "Paid spend"
    SETTINGS = "Settings"


@dataclass(frozen=True, slots=True)
class EffectLabel:
    action: str
    target: str
    access: Access

    @property
    def heading(self) -> str:
        return " ".join(part for part in (self.action, self.target) if part)

    def to_wire(self) -> dict[str, str]:
        return {"action_label": self.action, "target_label": self.target, "access_label": self.access.value}


# What each action that is not a file change may touch; its words are `effect_words.ACTION_WORDS`.
_ACCESS: Mapping[EffectAction, Access] = {
    EffectAction.PLUGIN_READ: Access.READ,
    EffectAction.READ_EXTERNAL: Access.READ,
    EffectAction.COUNT_BYTES: Access.READ,
    EffectAction.ENABLE_PACK: Access.SETTINGS,
    EffectAction.GLYPH_MOUNT: Access.SETTINGS,
    EffectAction.AGENT_PROFILE: Access.SETTINGS,
    EffectAction.COMMAND_RUN: Access.RUN,
    EffectAction.SCRIPT_LAUNCH: Access.RUN,
    EffectAction.MONITOR_PROBE: Access.RUN,
    EffectAction.AUTOMATION: Access.RUN,
    EffectAction.WORKSPACE_EVALUATE: Access.RUN,
    EffectAction.WORKSPACE_COMPARE: Access.RUN,
    EffectAction.HILLCLIMB_LAUNCH: Access.SPEND,
    EffectAction.SWARM_LAUNCH: Access.SPEND,
    EffectAction.EXPAND_CAPACITY: Access.RUN,
    EffectAction.BOX_AGENT_LAUNCH: Access.SPEND,
    EffectAction.SECURITY_CHANGE: Access.WRITE,
    EffectAction.OUTSIDE_WRITE: Access.WRITE,
    EffectAction.MCP_CALL: Access.WRITE,
    EffectAction.MEMORY_ADOPT: Access.WRITE,
}


def _plugin_target(context: tuple[str, ...]) -> str:
    if len(context) == 1 and "/" in context[0]:
        context = ("", context[0])
    package, *path = context or ("",)
    name = path[-1].rsplit("/", 1)[-1] if path else ""
    if name:
        stem = name.rsplit(".", 1)[0] if "." in name.lstrip(".") else name
        name = re.sub(r"[-_]+", " ", stem).strip().capitalize()
    return " · ".join(part for part in (name, package) if part) or "Extension"


def effect_label(action: str | None, target: str | None, *, exists: bool | None = None,
                 context: tuple[str, ...] = ()) -> EffectLabel:
    """Name what an effect does to what. `exists` picks Create or Replace for a file."""
    raw = target or ""
    synthetic = _SYNTHETIC.fullmatch(raw)
    key = effect_action(action, raw)
    if key is EffectAction.PLUGIN_READ:
        return EffectLabel("Read", _plugin_target(context), Access.READ)
    if key in _ACCESS:
        words = ACTION_WORDS[key]
        # A runtime temp filename names no target: the action's own word does.
        return EffectLabel(words.verb, words.thing if synthetic else raw, _ACCESS[key])
    if synthetic:
        return EffectLabel("Change", "", Access.WRITE)
    verb = "Create" if exists is False else "Replace" if exists else "Edit"
    return EffectLabel(verb, raw, Access.WRITE)


class EffectLabels:
    """Remember each proposal's action and target so later decisions can name it."""

    def __init__(self) -> None:
        self._effects: OrderedDict[str, tuple[str | None, str, bool | None]] = OrderedDict()

    def observe(self, event: Mapping) -> None:
        data = event.get("payload") or {}
        effect = data.get("effect")
        if event.get("kind") != "effect.proposed" or not isinstance(effect, str):
            return
        action = data.get("action") if isinstance(data.get("action"), str) else None
        target = data.get("target") if isinstance(data.get("target"), str) else ""
        before = data.get("before_digest", data.get("before"))
        exists = None if "before_digest" not in data and "before" not in data else before is not None
        self._effects[effect] = (action, target, exists)
        if len(self._effects) > _TRACK_LIMIT:
            self._effects.popitem(last=False)

    def target(self, effect: str) -> str:
        """The proposal's target path, or empty when the proposal is not in view."""
        return self._effects.get(effect, (None, "", None))[1]

    def label(self, effect: str, fallback_target: str, context: tuple[str, ...] = ()) -> EffectLabel:
        action, target, exists = self._effects.get(effect, (None, fallback_target, None))
        return effect_label(action, target or fallback_target, exists=exists, context=context)


_DECLINES = frozenset({"decline", "declined", "deny", "denied", "abort", "reject", "rejected"})


_FILE_VERBS = frozenset({"Create", "Replace", "Edit"})


def decision_subject(label: EffectLabel) -> str:
    """A file change names the file alone (`statement.txt`); other effects keep their verb."""
    return label.target if label.action in _FILE_VERBS and label.target else label.heading


def decision_row(kind: str, data: Mapping, verdict, labels: EffectLabels,
                 context: tuple[str, ...] = ()) -> tuple[str, str | None]:
    """`Denied · statement.txt · 1:40 PM`, as the terminal reads; the effect id only in the detail.

    The owner's own decision names no one; a policy decision says `by <policy>`.
    """
    if kind in {"effect.approved", "effect.denied", "effect.deferred", "effect.superseded"}:
        label = labels.label(verdict.effect, verdict.path, context)
        by = verdict.by() if hasattr(verdict, "by") else ""
        when = local_clock(getattr(verdict, "at", None))
        parts = (verdict.verdict, decision_subject(label), by, verdict.reason or "", when)
        text = " · ".join(part for part in parts if part)
        return text, (f"Effect · {verdict.effect}" if verdict.effect else None)
    # Tool-call decisions recorded by an external agent (Codex) carry a method, not an effect.
    choice = str(data.get("decision") or "").lower()
    word = "Denied" if choice in _DECLINES else "Approved" if choice else "Resolved"
    method = str(verdict.path or "Tool call").replace("/", " ").replace("_", " ").strip()
    return f"{word} · {method.capitalize()}", None
