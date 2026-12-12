"""Command discovery and local journal overlays for the attached terminal."""

from __future__ import annotations

import re
import shlex
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from uuid import uuid4

from . import permission_mode
from .client import Client, Rejected, bound_workspace
from .commands import (
    Action,
    AgentUi,
    AgentUiPolicy,
    Cancel,
    Command,
    CommandResult,
    Dock,
    Failed,
    Feedback,
    FollowLink,
    Layout,
    Link,
    OpenRun,
    Operate,
    Overlay,
    Panel,
    PanelGroup,
    Research,
    RunOpening,
    SelectEvent,
    Skills,
    StatusRow,
    Steer,
    View,
    Withdraw,
    WorkflowInspection,
)
from .commands import (
    CommandSpec as _Spec,
)
from .composer_failed import FailedAction
from .edition import (
    AutoApproveUnavailable,
    Edition,
    EditionUnavailable,
    Feature,
    SubagentsPack,
    command_available,
    require_feature,
)
from .history_wire import input_text, message_text
from .limits import LIMITS
from .omission import clip_bytes
from .permission_mode import PermissionMode

# A generated `/new` run id is `run-` plus this many hex digits of a uuid4: short enough to
# type into `/resume`, wide enough (48 bits) that two runs in one store never collide.
RUN_SUFFIX_HEX = 12
from . import approvals, context_panel, history, subscriptions
from .notify import notify_handler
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




def resolve(draft: str, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF) -> Command:
    """Resolve a slash spelling to its canonical command and argument text."""
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        raise ValueError("Expected a slash command")
    token = words[0][1:]
    spec = _LOOKUP.get(token)
    if spec is None or not command_available(spec.name, edition, pack):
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
    return Command(spec.name, rest, pack)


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


def permission_modes(edition: Edition) -> tuple[PermissionMode, ...]:
    """Picker rows for EDITION; editions without auto-approve never offer YOLO."""
    return permission_mode.available(edition)


def permissions(client, profile, revision, mode: PermissionMode | str):
    mode = mode if isinstance(mode, PermissionMode) else PermissionMode.parse(mode)
    # A client without an edition gets public privileges (pinned in test_leftovers_tui).
    if mode not in permission_mode.available(getattr(client, "edition", Edition.PUBLIC)):
        raise AutoApproveUnavailable()
    if client.viewer is not None:
        raise ValueError("Changing permissions requires the owner terminal")
    if not revision:
        raise ValueError("An active run profile is required")
    updated = profile.copy()
    if mode is PermissionMode.YOLO:
        updated["permissions"] = mode.value
    else:
        updated.pop("permissions", None)
    try:
        result = client.send("configure", profile=updated, expected_revision=revision)
    except Rejected as error:
        if mode is PermissionMode.YOLO and "unknown field `permissions`" in str(error):
            raise ValueError("YOLO requires an updated Synth Code runtime") from error
        raise
    if not result["active"]:
        raise ValueError("Permission change was not activated")
    return "Permissions · " + mode.title


def binding_detail(binding, model=None, effort=None, tier=None, *, show_provider=True):
    if binding == "inkling-2-mini":
        model_detail = " ".join(filter(None, (model or binding, tier)))
        return f"Synth / {model_detail}" if show_provider else model_detail
    if binding == "chatgpt-subscription":
        model_detail = " ".join(filter(None, (model or "gpt-6.2-sol", effort, tier)))
        return f"Codex / {model_detail}" if show_provider else model_detail
    return binding if show_provider else (model or "")


def role_bindings(profile):
    return [f"{public_role(role)} · {binding_detail(profile[role])}" for role in ("core", "side")]


def _identifier(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value) is not None


def menu(prefix: str = "", edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF) -> tuple[str, ...]:
    """Return menu rows for the slash draft, including discoverable aliases."""
    token, *_ = prefix.split(maxsplit=1) or [""]
    matches = []
    for spec in _COMMANDS:
        if not command_available(spec.name, edition, pack):
            continue
        names = tuple(
            name for name in spec.spellings if name.startswith(token.removeprefix("/"))
        )
        if names:
            usage = " · ".join(spec.usage(name, edition) for name in names)
            matches.append(f"{usage}  {spec.help}")
    return tuple(matches)


def completions(draft, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF):
    if not draft.startswith("/") or any(ch.isspace() for ch in draft):
        return []
    prefix = draft[1:]
    choices = [
        ("/" + name, spec)
        for name, spec in _LOOKUP.items()
        if name.startswith(prefix)
        and (prefix or name == spec.name)
        and command_available(spec.name, edition, pack)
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
        excerpts.append(clip_bytes(excerpt.decode(), LIMITS.slash_excerpt_bytes))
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


def dispatch(command: Command, client: Client) -> CommandResult:
    """Run the command's registry handler; the terminal applies its typed result."""
    return _LOOKUP[command.name].handler(command, client)


def overlay(command: Command, client: Client) -> str | None:
    """Render a local command; None when its result is not an overlay."""
    result = dispatch(command, client)
    return result.text if isinstance(result, Overlay) else None


# A failed picker command keeps a journal record with its outcome.
_RECORDED_PICKER_FAILURES = ("/model", "/providers")


def records_failed_outcome(draft: str) -> bool:
    return draft.split()[0] in _RECORDED_PICKER_FAILURES


def retain_draft(draft: str) -> bool:
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        return True
    spec = _LOOKUP.get(words[0][1:])
    return spec is None or spec.retain_draft


def _login(command: Command, client: Client) -> StatusRow:
    if client.viewer is not None:
        raise ValueError("Login requires the owner terminal")
    return StatusRow(subscriptions.synth_login(command.rest))


def _feedback(command: Command, _client: Client) -> Feedback:
    feedback = require_feature(Feature.FEEDBACK)
    return Feedback(feedback.validate_message(command.rest))


def _view(view: View):
    def handler(_command: Command, _client: Client) -> View:
        return view

    return handler


def _help(command: Command, client: Client) -> Overlay:
    return Overlay("\n".join(menu(edition=client.edition, pack=command.pack)))


def _status(_command: Command, client: Client) -> Overlay:
    status, _, _ = _context(client)
    return Overlay("\n".join(status))


def model_bindings(client: Client) -> str:
    _, models, _ = _context(client)
    return "\n".join(["Role bindings", *models])


def _context_dock(_command: Command, client: Client) -> Dock:
    """`/context` docks above the composer so the conversation stays on screen."""
    view = client.send("owner_view")
    profile = view["profile"] if view["profile_revision"] is not None else None
    core_model = binding_detail(profile["core"]) if profile else "unconfigured"
    model = context_panel.gather(client.run, view, bound_workspace(client), core_model)
    return Dock(partial(context_panel.render, model))


def _agents_overlay(_command: Command, client: Client) -> Overlay:
    return Overlay(_agents(client))


def _version(_command: Command, _client: Client) -> Overlay:
    try:
        return Overlay(f"Synth Code {version('synth-code')}")
    except PackageNotFoundError as exc:
        raise ValueError("Synth Code package metadata is unavailable") from exc


def _action(action: Action):
    def handler(_command: Command, _client: Client) -> Action:
        return action

    return handler


def _operate(command: Command, _client: Client) -> Operate:
    return Operate(f"{command.name} {command.rest}" if command.rest else command.name)


def _skills(command: Command, client: Client) -> Skills:
    return Skills(_operate(command, client).text)


def _new_run(command: Command, client: Client) -> OpenRun:
    """No daemon call here: the terminal opens the run on its worker (SYN-6442)."""
    return OpenRun(RunOpening.NEW, command.rest or ("run-" + uuid4().hex[:RUN_SUFFIX_HEX]))


def _resume(command: Command, client: Client) -> Overlay | OpenRun:
    return OpenRun(RunOpening.RESUME, command.rest) if command.rest else Overlay(resume_menu(client))


_AGENT_UI = "agent-ui "


def _layout(command: Command, _client: Client) -> Action | AgentUi | Layout:
    if command.rest.startswith(_AGENT_UI):
        policy = command.rest.removeprefix(_AGENT_UI).strip()
        try:
            return AgentUi(AgentUiPolicy(policy))
        except ValueError:
            raise ValueError("Expected agent-ui on, ask or off") from None
    if command.rest == Action.RELOAD.value:
        return Action.RELOAD
    return Layout(command.rest)


def _panel(command: Command, _client: Client) -> Panel:
    if command.rest not in ("", "open", "close"):
        raise ValueError(f"Usage: /{command.name} [open|close]")
    group = PanelGroup.SUBAGENTS if command.name == "subagents" else PanelGroup.SIDE
    return Panel(group, command.rest == "close")


def _mcp(command: Command, client: Client) -> Action | Overlay | StatusRow:
    """`/mcp` opens the server picker; `/mcp ACTION ID` runs one action (SYN-6466)."""
    if client.viewer is not None:
        raise ValueError("MCP requires the owner terminal")
    try:
        require_feature(Feature.MCP)  # the host; a scope without `mcp` refuses typed
    except EditionUnavailable as error:
        raise ValueError(str(error)) from error
    from . import terminal_mcp
    if not command.rest:
        return Action.PICKER
    parts = command.rest.split()
    if len(parts) != 2:
        raise ValueError("Usage: /mcp [login|tools|enable|disable|logout ID]")
    grants = terminal_mcp.WorkspaceGrants(bound_workspace(client))
    overlay, text = terminal_mcp.run(parts[0], parts[1], terminal_mcp.ModuleHost(), grants)
    return Overlay(text) if overlay else StatusRow(text)


def _event(command: Command, _client: Client) -> SelectEvent:
    return SelectEvent(int(command.rest))


def _link(link: Link):
    def handler(command: Command, client: Client) -> FollowLink:
        return FollowLink(link, _operate(command, client).text)

    return handler


def _research(command: Command, client: Client) -> Research:
    return Research(_operate(command, client).text)


def _cancel(command: Command, _client: Client) -> Cancel:
    return Cancel(command.rest)


def _steer(command: Command, _client: Client) -> Steer:
    return Steer(command.rest)


def _withdraw(command: Command, _client: Client) -> Withdraw:
    return Withdraw(command.rest)


def _failed(command: Command, _client: Client) -> Failed:
    return Failed(FailedAction.parse(command.rest))


def _diff_overlay(command: Command, client: Client) -> Overlay:
    return Overlay(_diff(client, command.rest))


def _inspect_workflow(command: Command, client: Client) -> WorkflowInspection:
    workflow = require_feature(Feature.REVIEW_WORKFLOW)
    workspace = bound_workspace(client).resolve()
    return WorkflowInspection(workflow.inspect_from_terminal(client, shlex.split(command.rest), workspace))


def _save_workflow(command: Command, client: Client) -> Overlay:
    workflow = require_feature(Feature.REVIEW_WORKFLOW)
    workspace = bound_workspace(client).resolve()
    return Overlay(workflow.save_from_terminal(client, shlex.split(command.rest), workspace))


def _approvals(command: Command, client: Client) -> Overlay:
    if command.rest.strip() in {"stop", "clear"}:
        return Overlay(approvals.clear_grants(client))
    listing = approvals.listing(client, history.events(client), include_effect_state=True)
    return Overlay(approvals.format_listing(listing))


def _settings_apply(command: Command, client: Client) -> Overlay:
    return Overlay(settings_apply(client, command.rest))


_COMMANDS = (
    _Spec("help", "", "Show commands", ("commands", "?"), handler=_help),
    _Spec("exit", "", "Detach from this run", ("quit", "detach"), destructive=True, handler=_action(Action.DETACH)),
    _Spec("status", "", "Show run phase and journal cursor", handler=_status),
    _Spec("model", "[AGENT|side [MODEL [EFFORT]]]", "Choose a model for an agent or all side agents", handler=_action(Action.PICKER)),
    _Spec(
        "service-tier",
        "[standard|fast|ultrafast]",
        "Choose the active model's service tier",
        handler=_action(Action.PICKER),
    ),
    _Spec(
        "permissions",
        "[manual|yolo]",
        "Inspect or set workspace permissions",
        ("mode",),
        handler=_action(Action.PICKER),
    ),
    _Spec("yolo", "", "Allow workspace writes for the core agent", handler=_action(Action.PICKER)),
    _Spec("providers", "[set PROVIDER ROLE]", "Inspect accounts and assign providers", handler=_action(Action.PICKER)),
    _Spec("login", "[status|synth|synth device|codex|mcp ID]", "Check or connect your Synth or Codex account", handler=_login),
    _Spec("feedback", "MESSAGE", "Send feedback to Synth", retain_draft=False, handler=_feedback),
    _Spec("layout", "[ACTION]", "Manage mounted views", handler=_layout),
    _Spec("subagents", "[open|close]", "Inspect delegated agents", handler=_panel),
    _Spec("sideagents", "[open|close]", "Show or hide side agents", ("side",), handler=_panel),
    _Spec("mcp", "[login|tools|enable|disable|logout ID]", "Manage MCP servers for this workspace", handler=_mcp),
    _Spec("sidebar", "", "Toggle the side-agent Temper inspector", handler=_view(View.SIDEBAR)),
    _Spec("agents", "", "Show agents and delegated work", handler=_agents_overlay),
    _Spec("context", "", "Show what the agents read: docs, skills, memory", handler=_context_dock),
    _Spec("compact", "", "Checkpoint recent conversation excerpts", handler=_action(Action.COMPACT)),
    _Spec("settings-apply", "[ROLE]", "Apply a queued model change now", handler=_settings_apply),
    _Spec("version", "", "Show the installed Synth Code version", handler=_version),
    _Spec("notify", "off|bell|osc9", "Alert when a turn finishes or an approval waits", handler=notify_handler),
    _Spec("new", "[RUN]", "Open a new run", ("clear",), destructive=True, handler=_new_run),
    _Spec("resume", "[RUN]", "List or open recorded runs", handler=_resume),
    _Spec("trace", "", "Open the journal timeline", handler=_view(View.TRACE)),
    _Spec("back", "", "Return to the conversation", handler=_view(View.BACK)),
    _Spec("diff", "[EFFECT]", "Review a pending edit", handler=_diff_overlay),
    _Spec("workflow", "why|preview-diff …", "Inspect workflow history or preview a revision", handler=_inspect_workflow),
    _Spec(
        "save-workflow",
        "FILE --name NAME --panel ID --episode ID --receipt SEQ --on KIND --field KEY --equals JSON",
        "Save as workflow",
        handler=_save_workflow,
    ),
    _Spec("event", "SEQ", "Inspect a journal event", handler=_event),
    _Spec("command-log", "JOB [stdout|stderr] [OFFSET]", "Read command output", handler=_operate),
    _Spec("cause", "", "Inspect the selected event’s cause", handler=_link(Link.CAUSE)),
    _Spec("grade", "", "Inspect the selected panel’s grade", handler=_link(Link.GRADE)),
    _Spec("constraint", "", "Inspect the selected panel’s constraint", handler=_link(Link.CONSTRAINT)),
    _Spec("explain", "TURN [--seed SEED]", "Trace a turn or paired seed", handler=_research),
    _Spec("recommend", "TURN", "Rank paired evidence and suggest an experiment", handler=_research),
    _Spec("preference", "[MODE] [--note TEXT]", "Show or revise evidence order", handler=_research),
    _Spec("choose", "TURN SEED REASON", "Record the next experiment", handler=_research),
    _Spec("study", "SPEC STAGE [ROUND]", "Seed, propose, or grade a study", handler=_operate),
    _Spec("trial", "", "Compare public evidence", handler=_action(Action.TRIAL)),
    _Spec("panel", "SEQ", "Open a decision panel", handler=_operate),
    _Spec("ask", "agent|side-agent MESSAGE", "Ask a role", public_arguments="agent MESSAGE", handler=_operate),
    _Spec("edit", "FILE REQUEST", "Propose a file edit", handler=_operate),
    _Spec("create", "FILE REQUEST", "Propose a new file", handler=_operate),
    _Spec("review", "EFFECT", "Inspect an edit receipt", handler=_operate),
    _Spec("approve", "[EFFECT] [DIGEST]", "Approve and apply a matching edit", handler=_operate),
    _Spec("deny", "[EFFECT] [DIGEST]", "Deny a matching edit", handler=_operate),
    _Spec("approvals", "[stop]", "List pending approvals; stop stops session auto-approval", handler=_approvals),
    _Spec("steer", "[TURN] MESSAGE", "Steer the current turn", handler=_steer),
    _Spec("cancel", "[TURN]", "Cancel the current turn", handler=_cancel),
    _Spec("failed", "retry|edit|discard", "Retry, edit or discard the oldest failed input", handler=_failed),
    _Spec("withdraw", "[N]", "Withdraw a typed-ahead prompt before it is sent", handler=_withdraw),
    _Spec("checkpoint", "SEQ SUMMARY", "Record a context checkpoint", handler=_operate),
    _Spec("composition", "", "Show active capabilities", handler=_operate),
    _Spec("skills", "[ACTION [NAME]]", "List or configure skills", handler=_skills),
    _Spec("note", "KIND SCOPE ID REVISION TEXT", "Revise a document", handler=_operate),
    _Spec("profile", "FILE", "Load a profile", handler=_operate),
    _Spec("publish", "NOTEBOOK SEQ", "Publish a notebook at a journal cursor", handler=_operate),
    _Spec("pin", "NOTEBOOK PANEL CURSOR TRIAL [SHA256]", "Pin a panel with its trial receipt", handler=_operate),
)
_LOOKUP = {name: spec for spec in _COMMANDS for name in spec.spellings}
