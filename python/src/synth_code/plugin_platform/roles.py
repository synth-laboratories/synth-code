"""A package's roles, compiled into the runtime's own agent entries.

The run profile's `agents` list is the one roster: the runtime wakes from it, F2 and the Mac list
are drawn from it, and `configure` checks it again. A package's role becomes one more entry of the
same shape as Manager, Advisor and Visualizer. Its prompt opens with a line that says which package
it came from, so the roster itself records what to take out when the package goes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import TypeAlias

from ..client import Client, Rejected
from ..limits import LIMITS
from ..plugin_sdk.contracts import AgentRoleContract, PluginManifest
from ..project_file import ProjectFileRefused, read_text

__all__ = (
    "HeldRole",
    "PackageRoles",
    "RoleChange",
    "RoleRefusal",
    "RoleRefusalCode",
    "RoleRoster",
    "compile_role",
    "package_role_names",
    "shipped_agents",
)

CORE = "core"
_ORIGIN = re.compile(r"\A\[plugin (?P<plugin>[^@\s]+)@(?P<version>\S+) (?P<digest>\S+)\]\n")
_CADENCE = re.compile(r"\Aevery:(?P<seconds>[1-9][0-9]*)s\Z")
_MESSAGING_TOOL = "queue_to"

AgentWire: TypeAlias = Mapping[str, object]


class RoleRefusalCode(StrEnum):
    TOOL_UNAVAILABLE = "role_tool_unavailable"
    CONTEXT_UNAVAILABLE = "role_context_unavailable"
    DENIES_ITS_OWN_TOOL = "role_denies_its_own_tool"
    DELEGATION_UNSUPPORTED = "role_delegation_unsupported"
    TARGET_UNKNOWN = "role_message_target_unknown"
    NAME_TAKEN = "role_name_taken"
    SKILL_MISSING = "role_skill_missing"
    SKILL_REFUSED = "role_skill_refused"
    SIDE_AGENTS_OFF = "side_agents_off"
    PROFILE_MISSING = "run_profile_missing"
    RUNTIME_REFUSED = "runtime_refused_roster"
    RUNTIME_UNREACHABLE = "runtime_unreachable"


class RoleRefusal(ValueError):
    def __init__(self, code: RoleRefusalCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class PackageRoles:
    """One installed package with roles, and the folder its reviewed files are in."""

    manifest: PluginManifest
    digest: str
    folder: Path
    running: bool


@dataclass(frozen=True, slots=True)
class HeldRole:
    name: str
    plugin_id: str
    code: RoleRefusalCode
    detail: str


@dataclass(frozen=True, slots=True)
class RoleChange:
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    held: tuple[HeldRole, ...] = ()


@cache
def shipped_agents() -> tuple[AgentWire, ...]:
    """Manager, Advisor and Visualizer as the runtime ships them."""
    path = Path(__file__).resolve().parents[1] / "agents.default.json"
    return tuple(json.loads(path.read_text(encoding="utf-8")))


@cache
def _side_agent_reach() -> tuple[frozenset[str], frozenset[str]]:
    """The tools and context items a side agent may have: what the shipped ones use.

    None of them edits the workspace, answers an approval or starts compute.
    """
    tools: set[str] = set()
    items: set[str] = set()
    for agent in shipped_agents():
        tools.update(agent["tools"])
        items.update(agent["context"]["items"])
    return frozenset(tools), frozenset(items)


def package_role_names(agents: Sequence[AgentWire]) -> dict[str, str]:
    """The entries that came from a package: ``{role name: package id}``."""
    found: dict[str, str] = {}
    for agent in agents:
        text = agent["prompt"].get("inline", {}).get("text", "")
        if (origin := _ORIGIN.match(text)) is not None:
            found[agent["name"]] = origin["plugin"]
    return found


def compile_role(package: PackageRoles, role: AgentRoleContract, *, names: frozenset[str]) -> AgentWire:
    """The runtime entry for ``role``, or the reason the runtime could not honour it.

    ``names`` holds every other agent of the roster, so a message target is a real recipient.
    """
    tools, items = _side_agent_reach()
    if role.id in names or role.id == CORE:
        raise RoleRefusal(RoleRefusalCode.NAME_TAKEN, f"{role.id} is taken")
    if role.delegation_limit:
        raise RoleRefusal(RoleRefusalCode.DELEGATION_UNSUPPORTED, "a side agent starts no agents")
    if denied := sorted(set(role.denied_actions) & set(role.allowed_tools)):
        raise RoleRefusal(RoleRefusalCode.DENIES_ITS_OWN_TOOL, f"{', '.join(denied)} both allowed and denied")
    if unknown := sorted(set(role.allowed_tools) - tools):
        raise RoleRefusal(RoleRefusalCode.TOOL_UNAVAILABLE, f"{', '.join(unknown)} not a side agent tool")
    if unknown := sorted(set(role.context_sources) - items):
        raise RoleRefusal(RoleRefusalCode.CONTEXT_UNAVAILABLE, f"{', '.join(unknown)} not a context item")
    if unknown := sorted(set(role.message_targets) - names - {CORE}):
        raise RoleRefusal(RoleRefusalCode.TARGET_UNKNOWN, f"{', '.join(unknown)} not in this run")
    granted = list(role.allowed_tools)
    if role.message_targets and _MESSAGING_TOOL not in granted:
        granted.append(_MESSAGING_TOOL)
    cadence, signals = _wake(role)
    return {
        "name": role.id,
        "role": "side",
        "enabled": True,
        "prompt": {"inline": {"text": _prompt(package, role)}},
        "tools": granted,
        "wake": {"cadence": cadence, "signals": signals, "skip_when_unchanged": True},
        "context": {"items": list(role.context_sources)},
        "grants": {
            "queue_to": list(role.message_targets),
            "revise_others": False,
            "workspace_write": False,
            "manage_monitors": False,
        },
        "self_tune": False,
    }


def _wake(role: AgentRoleContract) -> tuple[object, list[str]]:
    """``every:<n>s`` is the timer; everything else is a signal the runtime parses or refuses."""
    cadence: object = "none"
    signals = [f"user.asked:{role.id}"]
    for condition in role.wake_conditions:
        if (timer := _CADENCE.match(condition)) is not None:
            cadence = {"every": {"seconds": int(timer["seconds"])}}
        elif condition not in signals:
            signals.append(condition)
    return cadence, signals


def _prompt(package: PackageRoles, role: AgentRoleContract) -> str:
    manifest = package.manifest
    skills = {skill.id: skill for skill in manifest.skills}
    parts = [
        f"[plugin {manifest.id}@{manifest.version} {package.digest}]\nYou are {role.display_name}. {role.purpose}"
    ]
    if role.denied_actions:
        parts.append("You may not: " + ", ".join(role.denied_actions) + ".")
    for name in role.skills:
        if (skill := skills.get(name)) is None:
            raise RoleRefusal(RoleRefusalCode.SKILL_MISSING, f"{name} not in the package")
        try:
            body = read_text(package.folder, skill.path, limit=LIMITS.context_skill_bytes)
        except ProjectFileRefused as error:
            raise RoleRefusal(RoleRefusalCode.SKILL_REFUSED, str(error)) from error
        if body is None:
            raise RoleRefusal(RoleRefusalCode.SKILL_MISSING, f"{skill.path} not in the package")
        parts.append(f"## {name}\n{body.strip()}")
    return "\n\n".join(parts)


class RoleRoster:
    """Keep the active run's agents in step with the packages that may run."""

    def __init__(self, client: Callable[[], Client | None], packages: Callable[[], Sequence[PackageRoles]]) -> None:
        self._client = client
        self._packages = packages
        self._held: tuple[HeldRole, ...] = ()

    @property
    def held(self) -> tuple[HeldRole, ...]:
        """Roles of running packages that the last pass could not add, each with its reason."""
        return self._held

    def reconcile(self) -> RoleChange:
        """Write the roster once if it differs. The runtime refuses it whole or takes it whole.

        A runtime that does not answer holds the roles with that reason; the next pass tries again.
        """
        change = self._write()
        self._held = change.held
        return change

    def _write(self) -> RoleChange:
        if (client := self._client()) is None:
            return RoleChange()
        wanted = tuple(
            (package, role)
            for package in self._packages() if package.running
            for role in package.manifest.agents
        )
        try:
            return self._apply(client, wanted)
        except OSError as error:
            # The error's own text names the socket path, so only its kind is kept.
            refusal = RoleRefusal(RoleRefusalCode.RUNTIME_UNREACHABLE, type(error).__name__)
            return RoleChange(held=tuple(_held(package, role, refusal) for package, role in wanted))

    def _apply(self, client: Client, wanted: Sequence[tuple[PackageRoles, AgentRoleContract]]) -> RoleChange:
        view = client.send("owner_view")
        before = package_role_names(_agents(view.get("profile")))
        if not wanted and not before:
            return RoleChange()
        try:
            profile, revision, kept = self._current(client)
        except RoleRefusal as refusal:
            return RoleChange(held=tuple(_held(package, role, refusal) for package, role in wanted))
        entries: list[AgentWire] = list(kept)
        held: list[HeldRole] = []
        for package, role in wanted:
            try:
                entries.append(compile_role(package, role, names=frozenset(e["name"] for e in entries)))
            except RoleRefusal as refusal:
                held.append(_held(package, role, refusal))
        after = package_role_names(entries)
        if entries == list(_agents(profile)):
            return RoleChange(held=tuple(held))
        agents = {} if entries == [_stored(agent) for agent in shipped_agents()] else {"agents": entries}
        rest = {key: value for key, value in profile.items() if key != "agents"}
        try:
            client.send("configure", profile=rest | agents, expected_revision=revision)
        except Rejected as error:
            refusal = RoleRefusal(RoleRefusalCode.RUNTIME_REFUSED, str(error))
            fresh = tuple(_held(package, role, refusal) for package, role in wanted if role.id not in before)
            return RoleChange(held=(*held, *fresh))
        return RoleChange(
            added=tuple(name for name in after if name not in before),
            removed=tuple(name for name in before if name not in after),
            held=tuple(held),
        )

    @staticmethod
    def _current(client: Client) -> tuple[AgentWire, str, tuple[AgentWire, ...]]:
        """The run's profile, its revision and every agent that did not come from a package."""
        view = client.send("owner_view")
        profile, revision = view.get("profile"), view.get("profile_revision")
        if profile is None or revision is None:
            raise RoleRefusal(RoleRefusalCode.PROFILE_MISSING, "no run profile")
        if profile.get("subagents") != "on":
            raise RoleRefusal(RoleRefusalCode.SIDE_AGENTS_OFF, "side agents off")
        agents = _agents(profile)
        packaged = package_role_names(agents)
        return profile, revision, tuple(agent for agent in agents if agent["name"] not in packaged)


def _agents(profile: AgentWire | None) -> tuple[AgentWire, ...]:
    """The configured roster; a profile that names none runs the shipped one."""
    if profile is None or profile.get("subagents") != "on":
        return ()
    configured = profile.get("agents")
    return shipped_agents() if configured is None else tuple(configured)


def _stored(agent: AgentWire) -> AgentWire:
    """An entry as the runtime gives it back, with the two defaults it writes out."""
    return {"self_tune": False, **agent, "wake": {"skip_when_unchanged": False, **agent["wake"]}}


def _held(package: PackageRoles, role: AgentRoleContract, refusal: RoleRefusal) -> HeldRole:
    return HeldRole(role.id, package.manifest.id, refusal.code, refusal.detail)
