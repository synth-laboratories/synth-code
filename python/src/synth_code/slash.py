"""Command discovery and local journal overlays for the attached terminal."""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version

from .client import Client, Rejected
from .edition import AutoApproveUnavailable, Edition, auto_approve_available, command_available
from .history_wire import input_text, message_text
from . import approvals, history
from .operator import format_preview

__all__ = [
    "Command",
    "compact",
    "composition_result",
    "menu",
    "overlay",
    "public_role",
    "resolve",
    "resume_menu",
    "run_names",
    "settings_apply",
    "study_result",
]


@dataclass(frozen=True, slots=True)
class _Spec:
    name: str
    arguments: str
    description: str
    aliases: tuple[str, ...] = ()
    # Arguments the single-agent public edition offers, where they differ from beta's.
    public_arguments: str | None = None

    def usage(self, name: str, edition: Edition = Edition.BETA) -> str:
        arguments = self.arguments
        if edition is Edition.PUBLIC and self.public_arguments is not None:
            arguments = self.public_arguments
        return f"/{name} {arguments}" if arguments else f"/{name}"


_COMMANDS = (
    _Spec("help", "", "Show commands", ("commands", "?")),
    _Spec("exit", "", "Detach from this run", ("quit", "detach")),
    _Spec("status", "", "Show run phase and journal cursor"),
    _Spec("model", "[AGENT [MODEL [EFFORT]]]", "Choose a model for a live agent"),
    _Spec(
        "service-tier",
        "[standard|fast|ultrafast]",
        "Choose the active model's service tier",
    ),
    _Spec(
        "permissions",
        "[manual|yolo]",
        "Inspect or set workspace permissions",
        ("mode",),
    ),
    _Spec("yolo", "", "Allow workspace writes for the core agent"),
    _Spec("providers", "[set PROVIDER ROLE]", "Inspect accounts and assign providers"),
    _Spec("login", "[status|synth|synth device]", "Check or connect your Synth account"),
    _Spec("layout", "[ACTION]", "Manage mounted views"),
    _Spec("subagents", "[open|close]", "Inspect delegated agents"),
    _Spec("sideagents", "[open|close]", "Show or hide side agents", ("side",)),
    _Spec("mcp", "[side]", "Open the side-agent panel"),
    _Spec("sidebar", "", "Toggle the side-agent Temper inspector"),
    _Spec("agents", "", "Show agents and delegated work"),
    _Spec("context", "", "Show the active profile and latest checkpoint"),
    _Spec("compact", "", "Checkpoint recent conversation excerpts"),
    _Spec("settings-apply", "[ROLE]", "Apply a queued model change now"),
    _Spec("version", "", "Show the installed Synth Code version"),
    _Spec("new", "[RUN]", "Open a new run", ("clear",)),
    _Spec("resume", "[RUN]", "List or open recorded runs"),
    _Spec("trace", "", "Open the journal timeline"),
    _Spec("back", "", "Return to the conversation"),
    _Spec("diff", "[EFFECT]", "Review a pending edit"),
    _Spec("event", "SEQ", "Inspect a journal event"),
    _Spec("cause", "", "Inspect the selected event’s cause"),
    _Spec("grade", "", "Inspect the selected panel’s grade"),
    _Spec("constraint", "", "Inspect the selected panel’s constraint"),
    _Spec("explain", "TURN [--seed SEED]", "Trace a turn or paired seed"),
    _Spec("recommend", "TURN", "Rank paired evidence and suggest an experiment"),
    _Spec("preference", "[MODE] [--note TEXT]", "Show or revise evidence order"),
    _Spec("choose", "TURN SEED REASON", "Record the next experiment"),
    _Spec("study", "SPEC STAGE [ROUND]", "Seed, propose, or grade a study"),
    _Spec("trial", "", "Compare public evidence"),
    _Spec("panel", "SEQ", "Open a decision panel"),
    _Spec("ask", "agent|side-agent MESSAGE", "Ask a role", public_arguments="agent MESSAGE"),
    _Spec("edit", "FILE REQUEST", "Propose a file edit"),
    _Spec("create", "FILE REQUEST", "Propose a new file"),
    _Spec("review", "EFFECT", "Inspect an edit receipt"),
    _Spec("approve", "[EFFECT] [DIGEST]", "Approve and apply a matching edit"),
    _Spec("deny", "[EFFECT] [DIGEST]", "Deny a matching edit"),
    _Spec("approvals", "", "List pending approvals and recent decisions"),
    _Spec("steer", "[TURN] MESSAGE", "Steer the current turn"),
    _Spec("cancel", "[TURN]", "Cancel the current turn"),
    _Spec("checkpoint", "SEQ SUMMARY", "Record a context checkpoint"),
    _Spec("composition", "", "Show active capabilities"),
    _Spec("skills", "[ACTION [NAME]]", "List or configure skills"),
    _Spec("note", "KIND SCOPE ID REVISION TEXT", "Revise a document"),
    _Spec("profile", "FILE", "Load a profile"),
    _Spec("publish", "NOTEBOOK SEQ", "Publish a notebook at a journal cursor"),
)
_LOOKUP = {name: spec for spec in _COMMANDS for name in (spec.name, *spec.aliases)}


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    rest: str


def resolve(draft: str, edition: Edition = Edition.BETA) -> Command:
    """Resolve a slash spelling to its canonical command and argument text."""
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        raise ValueError("Expected a slash command")
    token = words[0][1:]
    spec = _LOOKUP.get(token)
    if spec is None or not command_available(spec.name, edition):
        raise ValueError(f"Unknown command /{token}. See /help.")
    rest = words[1].strip() if len(words) == 2 else ""
    if rest and not spec.arguments:
        raise ValueError(f"Usage: {spec.usage(spec.name, edition)}")
    if spec.name == "event":
        if not (rest.isascii() and rest.isdecimal()):
            raise ValueError(f"Usage: {spec.usage(spec.name, edition)}")
        if not rest.lstrip("0"):
            raise ValueError("Event sequence must be positive")
    if spec.name in ("new", "resume") and rest and not _identifier(rest):
        raise ValueError(f"Usage: {spec.usage(spec.name, edition)}")
    return Command(spec.name, rest)


def composition_result(receipt: dict) -> str:
    plugins = ", ".join(plugin["name"] for plugin in receipt["plugins"])
    capabilities = [
        f"{item['name']} {item['major']}.{item['minor']}" for item in receipt["capabilities"]
    ]
    return "\n".join(
        [
            "Active composition",
            f"Profile {receipt['profile'] or 'None'}",
            f"Plugins {plugins or 'None'}",
            "Capabilities",
            *(capabilities or ["None"]),
        ]
    )


def study_result(receipt: dict) -> str:
    if "measured" in receipt:
        grade = receipt["measured"]
        title = f"Study baseline · {receipt['game']} · {receipt['split']}"
        evidence = [
            f"Policy {receipt['policy_sha256']}",
            f"Summary {receipt['summary_sha256']}",
        ]
    else:
        grade = receipt["grade"]
        title = "Study grade"
        evidence = [f"Journal event #{receipt['seq']}", f"Policy {receipt['policy']}"]
    return "\n".join(
        [title, f"{grade['metric']} {grade['value']} · {grade['coverage']} scored", *evidence]
    )


def public_role(role: str | None) -> str:
    """Label built-in roles without treating unclassified actors as subagents."""
    return {
        None: "Core",
        "core": "Core",
        "agent": "Core",
        "side": "Side",
        "side-agent": "Side",
        "side_agent": "Side",
        "owner": "You",
    }.get(role, role)


PERMISSION_MODES = (
    ("manual", "Manual · Approve proposed file edits"),
    ("yolo", "YOLO · Write and run commands in the workspace"),
)


def permission_modes(edition: Edition) -> tuple[tuple[str, str], ...]:
    """Picker rows for EDITION; editions without auto-approve never offer YOLO."""
    if auto_approve_available(edition):
        return PERMISSION_MODES
    return tuple(row for row in PERMISSION_MODES if row[0] != "yolo")


def permissions(client, profile, revision, mode):
    if mode not in {"manual", "yolo"}:
        raise ValueError("Usage: /permissions [manual|yolo]")
    if mode == "yolo" and not auto_approve_available(getattr(client, "edition", Edition.BETA)):
        raise AutoApproveUnavailable()
    if client.viewer is not None:
        raise ValueError("Changing permissions requires the owner terminal")
    if not revision:
        raise ValueError("An active run profile is required")
    updated = profile.copy()
    if mode == "yolo":
        updated["permissions"] = mode
    else:
        updated.pop("permissions", None)
    try:
        result = client.send("configure", profile=updated, expected_revision=revision)
    except Rejected as error:
        if mode == "yolo" and "unknown field `permissions`" in str(error):
            raise ValueError("YOLO requires an updated Synth Code runtime") from error
        raise
    if not result["active"]:
        raise ValueError("Permission change was not activated")
    return "Permissions · " + ("YOLO" if mode == "yolo" else "Manual")


def binding_detail(binding, model=None, effort=None, tier=None, *, show_provider=True):
    if binding == "inkling-2-mini":
        model_detail = " ".join(filter(None, (model or binding, tier)))
        return f"Synth / {model_detail}" if show_provider else model_detail
    return binding if show_provider else (model or "")


def role_bindings(profile):
    return [f"{public_role(role)} · {binding_detail(profile[role])}" for role in ("core", "side")]


def _identifier(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value) is not None


def menu(prefix: str = "", edition: Edition = Edition.BETA) -> tuple[str, ...]:
    """Return menu rows for the slash draft, including discoverable aliases."""
    token, *_ = prefix.split(maxsplit=1) or [""]
    matches = []
    for spec in _COMMANDS:
        if not command_available(spec.name, edition):
            continue
        names = tuple(
            name for name in (spec.name, *spec.aliases) if name.startswith(token.removeprefix("/"))
        )
        if names:
            usage = " · ".join(spec.usage(name, edition) for name in names)
            matches.append(f"{usage}  {spec.description}")
    return tuple(matches)


def completions(draft, edition: Edition = Edition.BETA):
    if not draft.startswith("/") or any(ch.isspace() for ch in draft):
        return []
    prefix = draft[1:]
    choices = [
        ("/" + name, spec)
        for name, spec in _LOOKUP.items()
        if name.startswith(prefix)
        and (prefix or name == spec.name)
        and command_available(spec.name, edition)
    ]
    return sorted(choices, key=lambda choice: (choice[0] != draft, choice[0]))


def run_names(client: Client) -> tuple[str, ...]:
    """Read run IDs from the owning daemon in reverse creation order."""
    return tuple(client.send("owner_view")["runs"])


def resume_menu(client: Client) -> str:
    """Show which recorded runs can be opened through /resume."""
    rows = [f"{run} (current)" if run == client.run else run for run in run_names(client)]
    return "\n".join(["Recorded runs", *(rows or ["No recorded runs"])])


def _context(client: Client) -> tuple[list[str], list[str], list[str]]:
    return _context_rows(client.run, client.send("owner_view"))


def _context_rows(run, view) -> tuple[list[str], list[str], list[str]]:
    status = [f"Run {run}", f"Phase {view['phase']}", f"Journal cursor {view['cursor']}"]
    if (revision := view["profile_revision"]) is not None:
        status.append(f"Profile {revision}")
        models = role_bindings(view["profile"])
    else:
        status.append("Profile unconfigured")
        models = ["Agent · unconfigured", "Side agent · unconfigured"]
    checkpoint = view["checkpoint"]
    checkpoint_lines = (
        [
            f"Checkpoint {checkpoint['id']} · #{checkpoint['seq']} · through #{checkpoint['through']}",
            checkpoint["summary"],
        ]
        if checkpoint is not None
        else ["No checkpoint"]
    )
    status.extend(_context_usage_rows(view.get("context_usage")))
    return status, models, checkpoint_lines


def _context_usage_rows(usage: dict | None) -> list[str]:
    def number(value: int | None) -> str:
        return f"{value:,}" if type(value) is int and value >= 0 else "?"

    usage = usage or {}
    report = usage.get("last_report") or {}
    total, cached = report.get("input_tokens"), report.get("cached_tokens")
    uncached = total - cached if type(total) is int and type(cached) is int else None
    sequence = report.get("seq")
    source = f" · #{sequence}" if type(sequence) is int else ""
    return [
        "Core context usage",
        f"Latest reserved context · {number(usage.get('reserved_context_bytes'))} bytes",
        f"Last provider usage{source} · tokens",
        f"Input {number(total)} · cached {number(cached)} · uncached {number(uncached)}",
        f"Output {number(report.get('output_tokens'))} · reasoning {number(report.get('reasoning_tokens'))}",
    ]


_NODE_LABELS = {"core": "Core", "side": "Side agent", "subagent": "Subagent"}


def _agents(client: Client) -> str:
    view = client.send("owner_view")
    _, bindings, _ = _context_rows(client.run, view)
    nodes = view["nodes"]
    lines = list(bindings)
    if all(node["class"] != "subagent" for node in nodes):
        lines.append("Subagents · none")
    for node in nodes:
        identity, parent, phase, node_class = (
            node["id"],
            node["parent"],
            node["state"],
            node["class"],
        )
        label = _NODE_LABELS[node_class]
        if node_class == "side":
            lines.append(f"{label} {identity} · {phase}")
        else:
            lines.append(f"{label} {identity} · parent {public_role(parent)} · {phase}")
    return "\n".join(lines)


def _checkpoint_input(client: Client, operation: str) -> tuple[int, str]:
    view = client.send("owner_view", checkpoint_id=operation)
    if (previous := view["checkpoint"]) is not None:
        return previous["through"], previous["summary"]
    through = view["cursor"]
    snapshot = client.snapshot(at=through)
    excerpts = []
    for row in reversed(snapshot["transcript"]):
        if row["kind"] == "input":
            role = "owner"
            text = input_text(row["parts"])
        elif row["kind"] == "message":
            role = row["role"]
            text = message_text(client, row)
        else:
            continue
        if not text.strip():
            continue
        excerpt = f"#{row['seq']} {public_role(role)} · {' '.join(text.split())}".encode()
        if len(excerpt) > 224:
            excerpts.append(excerpt[:221].decode("utf-8", errors="ignore") + "…")
        else:
            excerpts.append(excerpt.decode())
        if len(excerpts) == 8:
            break
    if not excerpts:
        raise ValueError("No committed conversation to checkpoint")
    return through, "\n".join(
        [f"Recent conversation excerpts through #{through}", *reversed(excerpts)]
    )


def compact(client: Client, operation: str) -> str:
    """Save a bounded extractive checkpoint at the committed conversation cursor."""
    if not _identifier(operation):
        raise ValueError("Invalid checkpoint operation")
    through, summary = _checkpoint_input(client, operation)
    receipt = client.send("checkpoint", id=operation, through=through, summary=summary)
    return f"Checkpoint #{receipt['seq']} through #{receipt['through']}."


def settings_apply(client: Client, role: str) -> str:
    """Force ROLE's compaction boundary now and apply its queued model change."""
    role = role or "core"
    if not _identifier(role):
        raise ValueError("Usage: /settings-apply [ROLE]")
    receipt = client.send("set_settings_apply", role=role)
    if receipt.get("seq") is None:
        return f"No queued model change for {role}"
    boundary = " at a fresh thread with a recap" if receipt.get("thread_released") else ""
    return f"Applied queued model change for {role}{boundary} (#{receipt['seq']})"


def _diff(client: Client, effect: str) -> str:
    if effect and not _identifier(effect):
        raise ValueError("Usage: /diff [EFFECT]")
    if not effect:
        pending = approvals.pending_ids(client.send("owner_view"))
        if not pending:
            return "No pending edits"
        if len(pending) > 1:
            return "\n".join(["Pending edits", *(f"/diff {key}" for key in pending)])
        effect = pending[0]
    try:
        data = client.send("preview", effect=effect)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise ValueError("Attach to the running daemon to review a pending edit") from exc
    if data["phase"] not in ("proposed", "approved"):
        raise ValueError(f"Edit {effect!r} is {data['phase']}")
    return format_preview(data)


def overlay(command: Command, client: Client) -> str | None:
    """Render a local command, or defer to the terminal’s command handler."""
    if command.name == "help":
        return "\n".join(menu(edition=client.edition))
    if command.name in ("status", "model", "context"):
        status, models, checkpoint = _context(client)
        if command.name == "model":
            return "\n".join(["Role bindings", *models])
        if command.name == "context":
            return "\n".join([*status, *models, *checkpoint])
        return "\n".join(status)
    if command.name == "agents":
        return _agents(client)
    if command.name == "version":
        try:
            return f"Synth Code {version('synth-code')}"
        except PackageNotFoundError as exc:
            raise ValueError("Synth Code package metadata is unavailable") from exc
    if command.name == "resume" and not command.rest:
        return resume_menu(client)
    if command.name == "diff":
        return _diff(client, command.rest)
    if command.name == "approvals":
        return approvals.format_listing(approvals.listing(client, history.events(client)))
    if command.name == "settings-apply":
        return settings_apply(client, command.rest)
    return None
