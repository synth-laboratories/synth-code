"""Command discovery and local journal overlays for the attached terminal."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from functools import partial
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import uuid4

from . import permission_mode
from .agent_labels import AGENT_NAMES
from .client import Client, Rejected, bound_workspace
from .command_menu import Menu, Moment, grouped_help, offer, worded
from .commands import (
    Action,
    AgentUi,
    AgentUiPolicy,
    AskFiles,
    Cancel,
    Command,
    CommandResult,
    Dock,
    Failed,
    Feedback,
    FillDraft,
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
from .commands import CommandSpec as _Spec
from .composer_failed import FailedAction
from .edition import (
    AutoApproveUnavailable,
    Edition,
    EditionUnavailable,
    Feature,
    SubagentsPack,
    require_feature,
)
from .history_wire import message_text, shown_input
from .labels import code_label, refusal_words
from .limits import LIMITS
from .omission import clip_bytes
from .permission_mode import PermissionMode
from .unfinished_work import resume_work

# A generated `/new` run id is `run-` plus this many hex digits of a uuid4: short enough to
# type into `/resume`, wide enough (48 bits) that two runs in one store never collide.
RUN_SUFFIX_HEX = 12
from . import (
    approval_summary,
    approvals,
    context_panel,
    context_summary,
    history,
    session_status,
    subscriptions,
)
from .lite_plugins.discovery import command_offered
from .lite_plugins.setup import off_line
from .memory_command import memory_handler
from .notify import notify_handler
from .operator import format_preview
from .plugin_packages import NOT_INSTALLED
from .rerun import Installed, Rerun, changes, past_request
from .side_panel import MANAGER_AGENT
from .terminal_blocks import blocks_handler
from .terminal_plugins import owner_session, plugins_handler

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

def resolve(
    draft: str, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF, workspace: Path | None = None,
) -> Command:
    """Resolve a slash spelling to its canonical command and argument text."""
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        raise ValueError("Expected a slash command")
    token = words[0][1:]
    spec = _LOOKUP.get(token)
    if spec is None or not command_offered(spec.name, edition, pack, workspace):
        raise ValueError((spec and off_line(spec.name, edition, pack, workspace)) or f"Unknown command /{token} · /help")
    rest = words[1].strip() if len(words) == 2 else ""
    if (verb := rest.split(maxsplit=1)[:1]) and (part := dict(spec.verbs).get(verb[0])):
        return resolve(f"/{part} {rest.removeprefix(verb[0])}", edition, pack)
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
            f"Plugins       {plugins or '–'}",
            f"Capabilities  {', '.join(capabilities) or '–'}",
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
    if role is None:
        return AGENT_NAMES["core"]
    return AGENT_NAMES.get("side" if role in ("side-agent", "side_agent") else role, role)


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


def menu(
    prefix: str = "", edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF, workspace: Path | None = None,
) -> tuple[str, ...]:
    """Return menu rows for the slash draft, including discoverable aliases."""
    token, *_ = prefix.split(maxsplit=1) or [""]
    matches = []
    for spec in _COMMANDS:
        if not command_offered(spec.name, edition, pack, workspace):
            continue
        names = tuple(
            name for name in spec.spellings if name.startswith(token.removeprefix("/"))
        )
        if names:
            usage = " · ".join(spec.usage(name, edition) for name in names)
            matches.append(f"{usage}  {spec.help}")
    return tuple(matches)


def offered(
    draft: str, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF, workspace: Path | None = None,
    *, moments: Iterable[Moment] = (), authored: Iterable[str] = (),
) -> Menu:
    """The slash menu for DRAFT; AUTHORED are the commands entered in this session, oldest first."""
    if not draft.startswith("/"):
        return Menu()
    exact = _LOOKUP.get(draft[1:])
    if exact is not None and not command_offered(exact.name, edition, pack, workspace):
        # Spelled in full but not in this build: Enter says so instead of filling in another command.
        return Menu()
    moments = tuple(moments)
    specs = [worded(spec, moments) for spec in _COMMANDS if command_offered(spec.name, edition, pack, workspace)]
    words = [line.split(maxsplit=1)[0].removeprefix("/") for line in authored if line.startswith("/")]
    recent = [_LOOKUP[word].name for word in reversed(words) if word in _LOOKUP]
    return offer(draft, specs, moments=moments, recent=recent)


def completions(
    draft: str, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF, workspace: Path | None = None,
):
    return list(offered(draft, edition, pack, workspace).choices)


def run_names(client: Client) -> tuple[str, ...]:
    """Read run IDs from the owning daemon in reverse creation order."""
    return tuple(client.send("owner_view")["runs"])


def resume_menu(client: Client) -> str:
    """Show which recorded runs can be opened through /resume."""
    rows = [f"{run} (current)" if run == client.run else run for run in run_names(client)]
    return "\n".join(["Runs", *(rows or ["No earlier runs"])])


def _role_bindings(view: dict) -> list[str]:
    if view["profile_revision"] is None:
        return ["Agent · not set up", "Side agent · not set up"]
    return role_bindings(view["profile"])


_NODE_LABELS = {"core": "Core", "side": "Side agent", "subagent": "Subagent"}


def _agents(client: Client) -> str:
    view = client.send("owner_view")
    nodes = view["nodes"]
    lines = _role_bindings(view)
    for node in nodes:
        # Every subagent of Core says nothing about its parent; one of another agent names it.
        parent = "" if node["class"] == "side" or node["parent"] == "core" else f"for {public_role(node['parent'])}"
        lines.append(" · ".join(filter(None, (f"{_NODE_LABELS[node['class']]} {node['id']}", code_label(node["state"]), parent))))
    if all(node["class"] != "subagent" for node in nodes):
        lines.append("No subagents")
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
            text = shown_input(row)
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


# Subcommands whose text is private (`/memory remember TEXT`): it goes to the memory store only,
# never to the echo row, the saved view, the draft, history, the journal or a log.
_PRIVATE_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "memory": frozenset({"remember"}),
    "notebook": frozenset({"capture", "search", "open"}),
}


def private_command(draft: str) -> str | None:
    """`/memory remember` for `/memory remember TEXT`; None when the draft carries no private text."""
    words = draft.split(maxsplit=2)
    if len(words) < 2 or not words[0].startswith("/"):
        return None
    spec = _LOOKUP.get(words[0][1:])
    if spec is None or words[1] not in _PRIVATE_SUBCOMMANDS.get(spec.name, ()):
        return None
    return f"/{spec.name} {words[1]}"


def retain_draft(draft: str) -> bool:
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        return True
    if private_command(draft) is not None:
        return False
    spec = _LOOKUP.get(words[0][1:])
    return spec is None or spec.retain_draft


def echo_command(draft: str) -> str:
    """The `You ›` echo above a command's answer: `/memory remember` with no text; none for a non-retained draft."""
    if (private := private_command(draft)) is not None:
        return private
    return draft if retain_draft(draft) else ""


def public_command(draft: str) -> str:
    """The command as it may be echoed and stored: private text dropped, a non-retained draft's name only."""
    if (private := private_command(draft)) is not None:
        return private
    return draft if retain_draft(draft) else draft.split(maxsplit=1)[0]


def _login(command: Command, client: Client) -> StatusRow:
    if client.viewer is not None:
        raise ValueError("Login requires the owner terminal")
    if command.rest not in ("", "status"):
        client.rate_limit_tracker = None  # The figures may belong to the previous account.
    return StatusRow(subscriptions.synth_login(command.rest))


def _feedback(command: Command, _client: Client) -> Feedback:
    feedback = require_feature(Feature.FEEDBACK)
    return Feedback(feedback.validate_message(command.rest))


def _view(view: View):
    def handler(_command: Command, _client: Client) -> View:
        return view

    return handler


def _help(command: Command, client: Client) -> Overlay:
    workspace = bound_workspace(client)
    moments = (Moment.PAUSED,) if _pauses(client) else ()
    rows = {
        spec.name: f"{' · '.join(spec.usage(name, client.edition) for name in spec.spellings)}  {worded(spec, moments).help}"
        for spec in _COMMANDS if command_offered(spec.name, client.edition, command.pack, workspace)
    }
    return Overlay(grouped_help(rows))


def _portals(command: Command, client: Client) -> Overlay:
    """A bounded snapshot is safe to open while the agent is working."""
    from collections.abc import Mapping

    from .portals import Portal, request
    from .portals.hosts import glyph

    if client.viewer is not None:
        raise ValueError("Portals require the owner terminal")
    fields = command.rest.split()
    try:
        if not fields:
            reply = request(client, op="list")
            items = reply.get("items") if isinstance(reply, Mapping) else None
            if not isinstance(items, list):
                raise ValueError("Malformed portal list response")
            lines = [f"Portals · {len(items)}"]
            for row in items:
                if not isinstance(row, Mapping) or "name" not in row:
                    raise ValueError("Malformed portal list response")
                lines.append(f"{row['name']} · r{row.get('revision', 0)} · {row.get('title', row['name'])}")
            return Overlay("\n".join(lines))
        if len(fields) > 2:
            raise ValueError("Expected /portals [NAME [PAGE]]")
        portal = Portal(client, fields[0], "terminal")
        frame = portal.frame()
        ids = frame.get("ids") if isinstance(frame, Mapping) else None
        if not isinstance(ids, list):
            raise ValueError("Malformed portal frame")  # noqa: TRY004 - a malformed frame is a ValueError, as in the other refusals here
        if len(fields) == 2:
            if not fields[1].isascii() or not fields[1].isdigit() or len(fields[1]) > 2:
                raise ValueError("Invalid page number")
            page = int(fields[1])
            if not 1 <= page <= len(ids):
                raise ValueError("Page out of range")
            portal.select(frame, ids[page - 1])
            frame = portal.frame()
        return Overlay(glyph(frame))
    except (FileNotFoundError, ConnectionRefusedError, OSError) as exc:
        raise ValueError("Attach to the running daemon to open portals") from exc


def _status(command: Command, client: Client) -> Dock | Overlay:
    """`/status` docks where `/context` does; `--json` has the recorded values."""
    if command.rest not in ("", "--json"):
        raise ValueError("Usage: /status [--json]")
    from .terminal_footer import (
        limits_row,  # Lazy: the footer reads the picker, which reads this module.
    )

    view = client.send("owner_view")
    profile = view["profile"] if view["profile_revision"] is not None else None
    status = session_status.gather(
        client.run, view, client.session_facts, bound_workspace(client),
        limits_row(client.rate_limit_tracker, profile["core"] if profile else None), _installed_version(),
    )
    return Overlay(status.to_json()) if command.rest else Dock(partial(context_summary.render_status, status))


def model_bindings(client: Client) -> str:
    return "\n".join(["Role bindings", *_role_bindings(client.send("owner_view"))])


def _context_dock(command: Command, client: Client) -> Dock | Overlay:
    """`/context` docks above the composer; `details` lists every source and `--json` the recorded values."""
    if command.rest not in ("", "details", "--json"):
        raise ValueError("Usage: /context [details|--json]")
    view = client.send("owner_view")
    profile = view["profile"] if view["profile_revision"] is not None else None
    core_model = binding_detail(profile["core"]) if profile else "unconfigured"
    model = context_panel.gather(client.run, view, bound_workspace(client), core_model, state=client.state)
    if command.rest == "--json":
        return Overlay(context_panel.to_json(model))
    if command.rest == "details":
        return Dock(partial(context_panel.render, model))
    facts = client.session_facts or session_status.SessionFacts()
    core = facts.model or (profile["core"] if profile else None)
    return Dock(partial(context_summary.render_summary, model, session_status.fill_of(view, core)))


def _agents_overlay(_command: Command, client: Client) -> Overlay:
    return Overlay(_agents(client))


def _installed_version() -> str | None:
    try:
        return version("synth-code")
    except PackageNotFoundError:
        return None


def _version(_command: Command, _client: Client) -> Overlay:
    if (installed := _installed_version()) is None:
        raise ValueError("Synth Code package metadata is unavailable")
    return Overlay(f"Synth Code {installed}")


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


def _fork(command: Command, client: Client) -> OpenRun:
    """`/fork`: go on from this conversation in a new run. A thread of the app forks into one the app can open."""
    if command.rest:
        return OpenRun(RunOpening.FORK, command.rest)
    named = f"code-{uuid4()}" if client.run.startswith("code-") else "run-" + uuid4().hex[:RUN_SUFFIX_HEX]
    return OpenRun(RunOpening.FORK, named)


def _pauses(client: Client) -> list[str]:
    """The paused providers that `/resume` lets go on; a viewer cannot."""
    if client.viewer is not None:
        return []
    return [pause["provider"] for pause in client.send("owner_view").get("provider_pauses") or ()]


def _resume(command: Command, client: Client) -> Overlay | OpenRun | StatusRow:
    """`/resume RUN` opens a run. Without a run it goes on with this one where it is paused, else it lists the runs."""
    if command.rest:
        return OpenRun(RunOpening.RESUME, command.rest)
    if pauses := _pauses(client):
        resume_work(client, pauses)
        return StatusRow("Resumed")
    return Overlay(resume_menu(client))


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


def _manager(command: Command, client: Client) -> Action | Overlay | OpenRun | Operate:
    """Manager's chat, one of its sessions, or a message to it like `/ask manager MESSAGE`."""
    if not command.rest:
        return Action.MANAGER
    words = command.rest.split()
    if words != ["sessions"] and not (len(words) == 2 and words[0] == "open" and words[1].isdecimal()):
        return Operate(f"ask {MANAGER_AGENT} {command.rest}")
    from .companion import manager_sessions
    from .companion.storage import Local

    return manager_sessions.command(command.rest, Local(client, bound_workspace(client)), run_names(client))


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


def _companion(command: Command, client: Client) -> Overlay:
    require_feature(Feature.SIDE_AGENTS_MCP)
    owner_session(client)
    from .companion import terminal as companion_terminal
    try:
        return companion_terminal.dispatch(command, client)
    except (KeyError, ValueError, OSError, TypeError) as error:
        from .companion.bridge import refusal
        raise ValueError(refusal_words(refusal(error))) from error


_MODEL_UI_SUBCOMMANDS = frozenset({
    "catalog",
    "select",
    "effort",
    "pending",
    "cancel-pending",
    "revise-pending",
})


def _model_ui_picker(client: Client, role: str | None = None):
    """The session picker, showing the runtime's current model and effort for each role."""
    from .model_ui import TuiModelPicker, UnifiedModelPicker

    attached = getattr(client, "model_ui_picker", None)
    if isinstance(attached, TuiModelPicker):
        tui = attached
    elif isinstance(attached, UnifiedModelPicker):
        active = role if role in attached.roles else attached.roles[0]
        tui = TuiModelPicker(attached, active_role=active)
    else:
        ensure = getattr(client, "ensure_model_picker", None)
        if callable(ensure):
            picker = ensure()
        else:
            from .session_model_picker import build_session_model_picker

            picker = build_session_model_picker(client)
            try:
                client.model_ui_picker = picker
            except (AttributeError, TypeError):
                pass
        active = role if role in picker.roles else picker.roles[0]
        tui = TuiModelPicker(picker, active_role=active)
    tui.open(role=role) if role is not None else (tui.open() if not tui.is_open else None)
    return tui


def _sync_model_selection(client: Client, tui) -> str:
    """Send the picker's selection to the runtime. Returns the effort text the runtime reports."""
    client.apply_model_selection(tui.picker.receipt(tui.active_role))
    return tui.picker.binding(tui.active_role).effort_display


def _resolve_model_token(proj, token: str) -> tuple[str, str]:
    aliases = {"codex": "chatgpt-subscription", "synth": "inkling-2-mini"}
    if "/" in token:
        raw_provider, model_id = token.split("/", 1)
        provider_id = aliases.get(raw_provider.lower(), raw_provider)
        for opt in proj.options:
            if opt.model_id == model_id and opt.provider_id in (raw_provider, provider_id):
                return opt.provider_id, opt.model_id
        return provider_id, model_id
    for opt in proj.options:
        if opt.model_id == token or opt.display_name.casefold() == token.casefold():
            return opt.provider_id, opt.model_id
    fallback_provider = (
        proj.binding.provider_id
        or (proj.options[0].provider_id if proj.options else "inkling-2-mini")
    )
    return fallback_provider, token


def _model(command: Command, client: Client) -> Action | Overlay | StatusRow:
    parts = command.rest.split()
    if not parts or parts[0].lower() not in _MODEL_UI_SUBCOMMANDS:
        return Action.PICKER
    if client.viewer is not None:
        raise ValueError("Changing models requires the owner terminal")
    from .model_ui import PickerError

    sub, args = parts[0].lower(), parts[1:]
    try:
        if sub in ("catalog", "pending", "cancel-pending") and len(args) > 1:
            raise ValueError(f"Usage: /model {sub} [ROLE]")
        if sub == "catalog":
            return Overlay("\n".join(_model_ui_picker(client, args[0] if args else None).render_lines()))
        if sub == "select":
            base_tui = _model_ui_picker(client)
            roles = set(base_tui.picker.roles)
            if len(args) == 1:
                role, model_token, effort = None, args[0], None
            elif len(args) == 2:
                if args[0] in roles:
                    role, model_token, effort = args[0], args[1], None
                else:
                    role, model_token, effort = None, args[0], args[1]
            elif len(args) == 3 and args[0] in roles:
                role, model_token, effort = args[0], args[1], args[2]
            else:
                raise ValueError("Usage: /model select [ROLE] MODEL [EFFORT]")
            tui = _model_ui_picker(client, role)
            proj = tui.picker.projection(tui.active_role)
            provider_id, model_id = _resolve_model_token(proj, model_token)
            receipt = tui.picker.select(
                tui.active_role,
                provider_id=provider_id,
                model_id=model_id,
                effort=effort,
            )
            effort_display = _sync_model_selection(client, tui)
            return StatusRow(" · ".join(filter(None, (receipt.target_label, receipt.display_name, effort_display))))
        if sub == "effort":
            if len(args) not in (1, 2):
                raise ValueError("Usage: /model effort [ROLE] EFFORT")
            role, effort = (None, args[0]) if len(args) == 1 else (args[0], args[1])
            tui = _model_ui_picker(client, role)
            proj = tui.picker.projection(tui.active_role)
            binding = proj.binding
            provider_id, model_id = binding.provider_id, binding.model_id
            if not provider_id or not model_id:
                chosen = next((opt for opt in proj.options if opt.is_current and opt.selectable), None)
                if chosen is None:
                    chosen = next((opt for opt in proj.options if opt.selectable), None)
                if chosen is None:
                    raise ValueError(f"No active model configured for {proj.target_label}")
                provider_id, model_id = chosen.provider_id, chosen.model_id
            receipt = tui.picker.select(
                tui.active_role,
                provider_id=provider_id,
                model_id=model_id,
                effort=effort,
                service_tier=binding.service_tier,
            )
            effort_display = _sync_model_selection(client, tui)
            return StatusRow(" · ".join(filter(None, (receipt.target_label, receipt.display_name, effort_display))))
        if sub == "pending":
            tui = _model_ui_picker(client, args[0] if args else None)
            proj = tui.picker.projection(tui.active_role)
            if proj.binding.pending_effort is None:
                return Overlay(f"{proj.target_label} · No pending effort change")
            return Overlay(
                f"{proj.target_label} · {proj.binding.pending_effort.display_state}\n"
                "Actions: /model cancel-pending · /model revise-pending EFFORT"
            )
        if sub == "cancel-pending":
            tui = _model_ui_picker(client, args[0] if args else None)
            res = tui.cancel_pending_effort()
            if not res.accepted:
                raise ValueError(res.message or "No pending effort change to cancel")
            _sync_model_selection(client, tui)
            return StatusRow(res.message or "Pending effort canceled")
        if len(args) not in (1, 2):
            raise ValueError("Usage: /model revise-pending [ROLE] EFFORT")
        role, effort = (None, args[0]) if len(args) == 1 else (args[0], args[1])
        tui = _model_ui_picker(client, role)
        res = tui.revise_pending_effort(effort)
        if not res.accepted:
            raise ValueError(res.message or f"Could not revise pending effort to {effort}")
        return StatusRow(_sync_model_selection(client, tui))
    except PickerError as error:
        raise ValueError(error.detail) from error


def _events(command: Command, client: Client) -> Overlay | StatusRow:
    try:
        require_feature(Feature.MCP)
    except EditionUnavailable as error:
        raise ValueError(str(error)) from error
    from . import terminal_events

    overlay, text = terminal_events.run(command.rest, terminal_events.ModuleEventsHost(), client=client)
    return Overlay(text) if overlay else StatusRow(text)


def _panels(command: Command, client: Client) -> Overlay | StatusRow:
    from . import terminal_surfaces

    is_overlay, text = terminal_surfaces.run_panels_command(command.rest, client=client)
    return Overlay(text) if is_overlay else StatusRow(text)


def _event(command: Command, _client: Client) -> SelectEvent:
    return SelectEvent(int(command.rest))


def _link(link: Link):
    def handler(command: Command, client: Client) -> FollowLink:
        return FollowLink(link, _operate(command, client).text)

    return handler


def _notebook(command: Command, client: Client) -> Overlay:
    notebook = require_feature(Feature.NOTEBOOK)
    try:
        return Overlay(notebook.run_slash(bound_workspace(client), client.run, command.rest))
    except notebook.NavigationError as refused:
        return Overlay(f"Notebook · {refusal_words(str(refused))}")


def _research_lite(command: Command, client: Client) -> Overlay | AskFiles:
    from . import research_ask, research_lite

    operation, _, rest = command.rest.partition(" ")
    if command.name == "research" and operation in ("enable", "disable", "update") and client.viewer is not None:
        raise ValueError("Lite plugins require local owner scope")
    if command.name == "index" and operation == "ask":
        return research_ask.ask_command(rest)
    if command.name == "index" and operation == "reader":
        return Overlay(research_ask.reader_command(research_lite.ResearchLiteClient(bound_workspace(client)), rest))
    return Overlay(research_lite.dispatch_slash_command(command.name, command.rest, bound_workspace(client), owner=client))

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


def _rerun(command: Command, client: Client) -> FillDraft:
    if client.viewer is not None:
        raise ValueError("Rerun requires the owner terminal")
    from . import plugin_registry

    if len(command.rest.split()) > 1:
        raise ValueError("Usage: /rerun [TURN]")
    past = past_request(client, command.rest or None)
    workspace, model = bound_workspace(client), client.send("owner_view")["profile"]["core"]
    context = plugin_registry.RegistryContext(workspace=workspace, client=client)

    def offered(name: str) -> bool:
        if name == model:
            return True
        options = _model_ui_picker(client).picker.projection("core").options
        return any(option.model_id == name and option.selectable for option in options)

    def installed(package: str) -> Installed | None:
        try:
            plugin = plugin_registry.inspect_plugin(context, package).plugin
        except plugin_registry.PluginNotFoundError:
            return None
        return Installed(plugin.enabled, plugin.identity.revision) if plugin.refusal_reason != NOT_INSTALLED else None

    filled = Rerun(past.text, changes(past, workspace=workspace, model=model, offered=offered, installed=installed))
    return FillDraft(filled.text, filled.status, filled.overlay)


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
    words = command.rest.split()
    if words and words[0] in {"stop", "clear"} and len(words) <= 2:
        return Overlay(approvals.clear_grants(client, words[1] if len(words) == 2 else None))
    if words:
        raise ValueError("Usage: /approvals [stop|clear]")
    listing = approvals.listing(client, history.events(client), include_effect_state=True)
    return Overlay(approval_summary.text(listing))


def _settings_apply(command: Command, client: Client) -> Overlay:
    return Overlay(settings_apply(client, command.rest))


_COMMANDS = (
    _Spec("help", "", "All commands", ("commands", "?"), handler=_help),
    _Spec("manager", "[MESSAGE|sessions|open N]", "Message Manager or open its sessions", handler=_manager),
    _Spec("exit", "", "Leave; the run goes on", ("quit", "detach"), destructive=True, handler=_action(Action.DETACH)),
    _Spec("portals", "[NAME [PAGE]]", "Pages this run published", handler=_portals),
    _Spec("status", "[--json]", "Model, context, cost and what is running", handler=_status),
    _Spec("usage", "", "Limits of your connected subscriptions", handler=_action(Action.PICKER)),
    _Spec("angel", "[ACTION [ARGS]]", "Open decisions and results of this session", retain_draft=False, handler=_companion),
    _Spec("keys", "[refresh]", "Access to models, speech and plugins", retain_draft=False, handler=_companion),
    _Spec("plugins", "[ACTION PACK]", "Plugins and their state", retain_draft=False, handler=plugins_handler),
    _Spec("notebook", "search|open|capture", "Search, open or add to the research notebook", handler=_notebook),
    _Spec("research", "[enable|disable PLUGIN|experiments]", "Research plugins and experiments", handler=_research_lite),
    _Spec("forge", "[list|create|revise|history|inspect|graph]", "Forge records", handler=_research_lite),
    _Spec("rhodes", "[list|submit|status|stream|cancel|export|replay]", "Rhodes experiments", handler=_research_lite),
    _Spec("index", "[ask|reader|list|add|remove|refresh|search|open|back]", "Ask or search your files and sources", handler=_research_lite),
    _Spec("experimental", "[ACTION PACK]", "Features still in trial", retain_draft=False, handler=_companion),
    _Spec("model", "[AGENT|side [MODEL [EFFORT]]]", "Model for the agent, a subagent or the side agents", handler=_model),
    _Spec(
        "service-tier",
        "[AGENT] [standard|fast|ultrafast]",
        "Speed tier of an agent's model",
        handler=_action(Action.PICKER),
    ),
    _Spec(
        "permissions",
        "[manual|yolo]",
        "What the agent may do without asking",
        ("mode",),
        handler=_action(Action.PICKER),
    ),
    _Spec("yolo", "", "Let the agent write without asking", handler=_action(Action.PICKER)),
    _Spec("providers", "[set PROVIDER ROLE]", "Accounts and which agent uses them", handler=_action(Action.PICKER)),
    _Spec("login", "[status|synth|synth device|codex|mcp ID]", "Sign in to Synth, Codex or an MCP server", handler=_login),
    _Spec("feedback", "MESSAGE", "Send feedback to Synth", retain_draft=False, handler=_feedback),
    _Spec("layout", "[ACTION]", "Layout of the views", handler=_layout),
    _Spec(
        "panels",
        "[list|show ID|hide ID|hide-all|scene NAME|screenshot [ID|--overview]|lua-check PATH]",
        "Panels and saved scenes",
        handler=_panels,
    ),
    _Spec("blocks", "[ID]", "Open a block and its keys", retain_draft=False, handler=blocks_handler),
    _Spec("subagents", "[open|close]", "Subagents and their results", handler=_panel),
    _Spec("sideagents", "[open|close]", "Side agents: what they watch and found", ("side",), handler=_panel),
    _Spec("mcp", "[login|tools|enable|disable|logout ID]", "MCP servers of this workspace", handler=_mcp),
    _Spec(
        "events",
        "[list|select|subscribe|poll|watch|unsubscribe …]",
        "Events from MCP servers",
        handler=_events,
    ),
    _Spec("sidebar", "", "Show or hide the side column", handler=_view(View.SIDEBAR)),
    _Spec("agents", "", "Every agent of this run", handler=_agents_overlay),
    _Spec("context", "[details|--json]", "What fills the context, and what the agent reads", handler=_context_dock),
    _Spec("memory", "[units VALUE|undo|reset|recall on|off [--forget]|remember TEXT]", "What this project remembers", handler=memory_handler),
    _Spec("compact", "", "Shorten the context to a checkpoint", handler=_action(Action.COMPACT)),
    _Spec("settings-apply", "[ROLE]", "Use a queued model change now", handler=_settings_apply),
    _Spec("version", "", "Installed version", handler=_version),
    _Spec("notify", "off|bell|osc9", "Alert when a turn ends or an approval waits", handler=notify_handler),
    _Spec("new", "[RUN]", "Start a new run", ("clear",), destructive=True, handler=_new_run),
    _Spec("resume", "[RUN]", "Open an earlier run", handler=_resume),
    _Spec("fork", "[RUN]", "Go on from here in a new run; this one stays as it is", destructive=True, handler=_fork),
    _Spec("trace", "", "Every recorded event of this run", handler=_view(View.TRACE)),
    _Spec("back", "", "Back to the conversation", handler=_view(View.BACK)),
    _Spec("diff", "[EFFECT]", "Review a pending edit", handler=_diff_overlay),
    _Spec("workflow", "why|preview-diff|save …", "A workflow's history, preview or saved copy", verbs=(("save", "save-workflow"),), handler=_inspect_workflow),
    _Spec(
        "save-workflow",
        "FILE --name NAME --panel ID --episode ID --receipt SEQ --on KIND --field KEY --equals JSON | --demonstrated --name NAME",
        "Save as workflow",
        handler=_save_workflow,
    ),
    _Spec("event", "SEQ", "One recorded event", handler=_event),
    _Spec("command-log", "JOB [stdout|stderr] [OFFSET]", "Output of a command", handler=_operate),
    _Spec("cause", "", "What caused the selected event", handler=_link(Link.CAUSE)),
    _Spec("grade", "", "Grade of the selected panel", handler=_link(Link.GRADE)),
    _Spec("constraint", "", "Constraint of the selected panel", handler=_link(Link.CONSTRAINT)),
    _Spec("explain", "TURN [--seed SEED]", "Why a turn or a paired seed came out as it did", handler=_research),
    _Spec("recommend", "TURN", "Rank paired evidence and suggest the next experiment", handler=_research),
    _Spec("preference", "[MODE] [--note TEXT]", "Order of the evidence", handler=_research),
    _Spec("choose", "TURN SEED REASON", "Record the next experiment", handler=_research),
    _Spec("study", "SPEC STAGE [ROUND]", "Seed, propose or grade a study", handler=_operate),
    _Spec("trial", "", "Compare public evidence", handler=_action(Action.TRIAL)),
    _Spec("panel", "SEQ", "A decision panel", handler=_operate),
    _Spec("ask", "agent|side-agent MESSAGE", "Message one agent", public_arguments="agent MESSAGE", handler=_operate),
    _Spec("edit", "FILE REQUEST", "Ask for an edit to a file", handler=_operate),
    _Spec("create", "FILE REQUEST", "Ask for a new file", handler=_operate),
    _Spec("review", "EFFECT", "Receipt of an edit", handler=_operate),
    _Spec("approve", "[EFFECT] [DIGEST]", "Approve and apply an edit", handler=_operate),
    _Spec("deny", "[EFFECT] [DIGEST]", "Deny an edit", handler=_operate),
    _Spec("later", "[EFFECT] [DIGEST]", "Leave an offered pack off for now", handler=_operate),
    _Spec("approvals", "[approve|deny|stop]", "Approvals that wait for an answer", verbs=(("approve", "approve"), ("deny", "deny")), handler=_approvals),
    _Spec("steer", "[TURN] MESSAGE", "Add to the turn that is running", handler=_steer),
    _Spec("cancel", "[TURN]", "Stop the turn that is running", handler=_cancel),
    _Spec("failed", "retry|edit|discard", "A message that was not delivered", handler=_failed),
    _Spec("rerun", "[TURN]", "An earlier request again, with what changed since", handler=_rerun),
    _Spec("withdraw", "[N]", "Take back a queued message", handler=_withdraw),
    _Spec("checkpoint", "SEQ SUMMARY", "Record a checkpoint", handler=_operate),
    _Spec("composition", "", "Plugins and capabilities of this run", handler=_operate),
    _Spec("skills", "[ACTION [NAME]]", "Skills and which are on", handler=_skills),
    _Spec("note", "KIND SCOPE ID REVISION TEXT", "Revise a document", handler=_operate),
    _Spec("profile", "FILE", "Load a profile", handler=_operate),
    _Spec("publish", "NOTEBOOK SEQ", "Publish a notebook", handler=_operate),
    _Spec("pin", "NOTEBOOK PANEL CURSOR TRIAL [SHA256]", "Pin a panel with its trial receipt", handler=_operate),
)
_LOOKUP = {name: spec for spec in _COMMANDS for name in spec.spellings}
