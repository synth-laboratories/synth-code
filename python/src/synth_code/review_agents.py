"""The side-agent entries of a run that reviews an external session's work.

The host asks for each review, so an entry here never edits the workspace, never changes another
agent and starts nothing. Advisor can be bound under a named profile that has its own prompt, tools
and wakes; the digest of the exact entry goes in the bind receipt.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Literal

__all__ = ["AdvisorProfile", "ProfileInvalid", "Role", "agent_digest", "review_agent"]

Role = Literal["advisor", "manager", "visualizer"]
AgentEntry = dict[str, object]

_ROLE_TOOLS: dict[Role, tuple[str, ...]] = {
    "advisor": ("memory_read", "glyph_summarize"),
    "manager": (),
    "visualizer": ("glyph_summarize",),
}
_CONTEXT_ITEMS: dict[Role, tuple[str, ...]] = {
    "advisor": ("evidence_cohort", "hypothesis", "prior_recommendations"),
    "manager": ("goal", "journal_digest_since_last_review", "previous_review_notes"),
    "visualizer": ("active_sources", "panel_specs", "width_tiers", "glyph_skills"),
}
# What any named profile may use: reads, and the one message to the host.
_READS = frozenset({"notify_user", "read_journal", "memory_read", "research_record_query", "glyph_summarize"})


class AdvisorProfile(StrEnum):
    EVIDENCE = "evidence"
    TASTE = "taste"


class ProfileInvalid(ValueError):
    """A shipped profile that does not decode, or asks for more than a reviewer may do."""

    code = "advisor_profile_invalid"

    def __init__(self, profile: str, cause: str) -> None:
        super().__init__(f"{self.code}: {profile}: {cause}")


@dataclass(frozen=True, slots=True)
class _Named:
    version: int
    prompt: str
    tools: tuple[str, ...]
    signals: tuple[str, ...]
    context: tuple[str, ...]


def decode_profile(name: str, raw: object) -> _Named:
    if not isinstance(raw, dict) or set(raw) != {"version", "prompt", "tools", "signals", "context"}:
        raise ProfileInvalid(name, "fields")
    lists: dict[str, tuple[str, ...]] = {}
    for field in ("tools", "signals", "context"):
        values = raw[field]
        if not isinstance(values, list) or not all(isinstance(value, str) and value for value in values):
            raise ProfileInvalid(name, field)
        lists[field] = tuple(values)
    if type(raw["version"]) is not int or raw["version"] < 1:
        raise ProfileInvalid(name, "version")
    if not isinstance(raw["prompt"], str) or not raw["prompt"].strip():
        raise ProfileInvalid(name, "prompt")
    if beyond := sorted(set(lists["tools"]) - _READS):
        raise ProfileInvalid(name, f"{', '.join(beyond)} is not a reviewer's tool")
    return _Named(raw["version"], raw["prompt"].strip(), **lists)


@cache
def _named(profile: AdvisorProfile) -> _Named:
    data = tomllib.loads(Path(__file__).with_name("advisor_profiles.toml").read_text(encoding="utf-8"))
    return decode_profile(profile.value, data.get(profile.value))


def review_agent(role: Role, profile: AdvisorProfile = AdvisorProfile.EVIDENCE) -> AgentEntry:
    """The entry for ``role``. A profile other than evidence applies to Advisor alone."""
    prompt: object = {"document": {"id": f"agent.playbook/{role}"}}
    tools: tuple[str, ...] = ("notify_user", "read_journal", *_ROLE_TOOLS[role])
    signals: tuple[str, ...] = ()
    context = _CONTEXT_ITEMS[role]
    if role == "advisor" and profile is not AdvisorProfile.EVIDENCE:
        named = _named(profile)
        prompt = {"inline": {"text": f"[advisor profile {profile.value} v{named.version}]\n{named.prompt}"}}
        tools, signals, context = named.tools, named.signals, named.context
    return {
        "name": role,
        "role": "side",
        "enabled": True,
        "prompt": prompt,
        "tools": list(tools),
        "wake": {"cadence": "none", "signals": list(signals), "skip_when_unchanged": False},
        "context": {"items": list(context)},
        "grants": {
            "queue_to": [],
            "revise_others": False,
            "workspace_write": False,
            "manage_monitors": False,
        },
        "self_tune": False,
    }


def agent_digest(entry: AgentEntry) -> str:
    """SHA-256 of the exact entry the runtime is configured with: prompt, tools, wakes and grants."""
    encoded = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"
