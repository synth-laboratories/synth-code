"""`/status`: the questions a person has about a session. `/status --json` has the recorded values."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from . import agent_box, extra_folder
from .home_paths import home_relative
from .labels import code_label
from .permission_mode import PermissionMode

__all__ = ["ContextFill", "SessionFacts", "SessionStatus", "context_window", "fill_of", "gather", "home_relative"]

# What `terminal_footer.limits_row` answers before the first `/usage` reading.
_LIMITS_NOT_READ = "–  Not read"
_ACTIVE_NODES = frozenset({"open", "running", "awaiting_approval", "stopping"})
_ACTIVE_TURNS = frozenset({"running", "awaiting_approval", "stopping"})


@dataclass(frozen=True, slots=True)
class SessionFacts:
    """What the terminal shows now and the journal view does not have. Set on each frame."""

    model: str | None = None
    effort: str | None = None
    cost_micros: int | None = None
    jobs: int = 0


@dataclass(frozen=True, slots=True)
class ContextFill:
    """How much of the model's window the last request used. Either number may be unreported."""

    tokens: int | None
    window: int | None
    # How the answer after this reading ended, when nobody reported what it used.
    unreported: str | None = None

    @property
    def over(self) -> bool:
        return self.tokens is not None and self.window is not None and self.tokens > self.window

    @property
    def label(self) -> str:
        if self.unreported is None:
            return self._reading
        answer = "last answer" if self.unreported == "completed" else "cut answer"
        if self.tokens is None:
            return f"–  Not reported for the {answer}"
        return f"{self._reading} · before the {answer}, which has no count"

    @property
    def _reading(self) -> str:
        if self.tokens is None:
            return "–  Not measured yet"
        if self.window is None:
            return f"{self.tokens:,} tokens · window size not known"
        share = 100 * self.tokens / self.window
        percent = "under 1" if 0 < share < 1 else f"{share:.0f}"
        amount = f"{self.tokens:,} of {self.window:,} tokens"
        return f"Over the limit · {percent}% · {amount}" if self.over else f"{percent}% full · {amount}"


def context_window(model: str | None) -> int | None:
    if not model:
        return None
    from .model_capability_matrix import documented_capability

    documented = documented_capability(model)
    return documented.context_tokens if documented is not None else None


def fill_of(view: Mapping, model: str | None) -> ContextFill:
    usage = view.get("context_usage") or {}
    tokens = (usage.get("last_report") or {}).get("input_tokens")
    uncounted = usage.get("unreported")
    return ContextFill(
        tokens if type(tokens) is int and tokens >= 0 else None, context_window(model),
        None if uncounted is None else uncounted["outcome"] or "completed")


def _count(number: int, one: str, many: str = "") -> str:
    return f"{number} {one if number == 1 else many or one + 's'}"


@dataclass(frozen=True, slots=True)
class SessionStatus:
    run: str
    view: Mapping
    facts: SessionFacts
    workspace: Path | None
    limits: str
    version: str | None

    @property
    def model(self) -> str | None:
        """The model in use. The Synth route has one model and its name is the provider's."""
        if self.facts.model:
            return self.facts.model
        core = (self.view.get("profile") or {}).get("core")
        if not core:
            return None
        from .model_capability_matrix import documented_capability

        return core if documented_capability(core) else None

    @property
    def cost(self) -> str | None:
        if self.facts.cost_micros is None:
            return None
        return f"${Decimal(self.facts.cost_micros).scaleb(-6):.2f}"

    @property
    def running(self) -> str:
        subagents = sum(node["class"] == "subagent" and node["state"] in _ACTIVE_NODES for node in self.view["nodes"])
        side = sum(row["phase"] in _ACTIVE_TURNS and row["role"] != "core" for row in self.view.get("side_activity") or ())
        parts = [
            _count(number, name)
            for number, name in ((subagents, "subagent"), (side, "side agent"), (self.facts.jobs, "job")) if number
        ]
        return " · ".join(parts) or "Nothing"

    @property
    def waiting(self) -> str | None:
        pending = len(self.view.get("pending_effects") or ())
        return _count(pending, "approval") if pending else None

    @property
    def permission(self) -> str | None:
        profile = self.view.get("profile")
        if not profile:
            return None
        return PermissionMode.parse(profile.get("permissions", PermissionMode.MANUAL.value)).title

    @property
    def extra_folder(self) -> str | None:
        found = extra_folder.shown(self.view)
        return None if found is None else " · ".join(filter(None, (home_relative(Path(found["path"])), found["fault"])))

    def rows(self) -> Sequence[tuple[str, str]]:
        """What is known. A value nobody reported has no row; `--json` names it."""
        fill = fill_of(self.view, self.model)
        rows = (
            ("Model", " · ".join(filter(None, (self.model, self.facts.effort)))),
            ("Context", fill.label if fill.tokens is not None else None),
            ("Cost", self.cost),
            ("Limits", self.limits if self.limits != _LIMITS_NOT_READ else None),
            ("Running", self.running),
            ("Needs you", self.waiting),
            ("Workspace", home_relative(self.workspace) if self.workspace else None),
            ("Box", agent_box.status_line(self.view)),
            ("Extra folder", self.extra_folder),
            ("Permissions", self.permission),
            ("Version", self.version),
        )
        return [(label, value) for label, value in rows if value]

    def to_json(self) -> str:
        view = self.view
        fill = fill_of(view, self.model)
        return json.dumps({
            "run": self.run,
            "phase": view["phase"],
            "phase_label": code_label(view["phase"]) if view["phase"] else None,
            "journal_cursor": view["cursor"],
            "profile_revision": view["profile_revision"],
            "model": self.model,
            "effort": self.facts.effort,
            "context": {"tokens": fill.tokens, "window": fill.window, **(view.get("context_usage") or {})},
            "cost_micros": self.facts.cost_micros,
            "limits": self.limits,
            "jobs": self.facts.jobs,
            "nodes": view["nodes"],
            "pending_effects": len(view.get("pending_effects") or ()),
            "workspace": str(self.workspace) if self.workspace else None,
            "extra_folder": view.get("extra_folder"),
            "agent_box": view.get("agent_box"),
            "permissions": (view.get("profile") or {}).get("permissions", PermissionMode.MANUAL.value),
            "version": self.version,
        }, indent=2, sort_keys=True, ensure_ascii=False)


def gather(
    run: str, view: Mapping, facts: SessionFacts | None, workspace: Path | None, limits: str, version: str | None,
) -> SessionStatus:
    return SessionStatus(run, view, facts or SessionFacts(), workspace, limits, version)
