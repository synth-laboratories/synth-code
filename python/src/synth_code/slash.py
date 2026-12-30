"""Command discovery and local journal overlays for the attached terminal."""

from __future__ import annotations

import re
import shlex
from collections.abc import Container, Iterable, Mapping
from functools import partial
from pathlib import Path
from uuid import uuid4

from . import permission_mode
from .agent_accounts import by_provider
from .agent_labels import public_role
from .client import Client, Rejected, bound_workspace
from .command_menu import Menu, Moment, grouped_help, offer, worded
from .commands import (
    INDEX_OPERATIONS,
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
from .edition import (
    AutoApproveUnavailable,
    Edition,
    EditionUnavailable,
    Feature,
    SubagentsPack,
    auto_approve_available,
    require_feature,
    side_agents_available,
)
from .history_wire import message_text, received_text, shown_input
from .labels import code_label, refusal_words
from .limits import LIMITS
from .notify import notify_handler
from .omission import clip_bytes
from .permission_mode import PermissionMode

# A generated `/new` run id is `run-` plus this many hex digits of a uuid4: short enough to
# type into `/resume`, wide enough (48 bits) that two runs in one store never collide.
RUN_SUFFIX_HEX = 12

__all__ = [
    "Command",
    "compact",
    "compact_before_model_switch",
    "composition_result",
    "menu",
    "overlay",
    "public_role",
    "resolve",
    "resume_menu",
    "run_names",
    "settings_apply",
    "study_result",
    "typed",
]

def _command_offered(name, edition, pack, workspace):
    from .lite_plugins.discovery import command_offered

    return command_offered(name, edition, pack, workspace)


def resolve(
    draft: str, edition: Edition = Edition.BETA, pack: SubagentsPack = SubagentsPack.OFF, workspace: Path | None = None,
) -> Command:
    """Resolve a slash spelling to its canonical command and argument text."""
    words = draft.split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        raise ValueError("Expected a slash command")
    token = words[0][1:]
    spec = _LOOKUP.get(token)
    if spec is None or not _command_offered(spec.name, edition, pack, workspace):
        from .lite_plugins.setup import off_line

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


def typed(draft: str, edition: Edition, pack: SubagentsPack, workspace: Path | None) -> Command:
    """The command that a person typed in the terminal. `/agents` alone opens the side agents, where there are any."""
    command = resolve(draft, edition, pack, workspace)
    if command.name == "agents" and not command.rest and side_agents_available(edition, pack):
        return resolve("/sideagents", edition, pack, workspace)
    return command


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


_AUTO_ALLOW_NAMES = frozenset({"auto-allow", "auto_allow", "autoallow"})


def is_auto_allow(spelling: str) -> bool:
    """True when SPELLING names the beta-only session auto-allow testing mode."""
    return spelling.strip().lower() in _AUTO_ALLOW_NAMES


def permission_modes(edition: Edition) -> tuple[PermissionMode, ...]:
    """Picker rows for EDITION; editions without auto-approve never offer YOLO."""
    return permission_mode.available(edition)


def permissions(client, profile, revision, mode: PermissionMode | str):
    from . import approvals

    edition = getattr(client, "edition", Edition.PUBLIC)
    if isinstance(mode, str) and is_auto_allow(mode):
        if not auto_approve_available(edition):
            raise AutoApproveUnavailable()
        if client.viewer is not None:
            raise ValueError("Changing permissions requires the owner terminal")
        if not revision:
            raise ValueError("An active run profile is required")
        client.auto_allow = True
        updated = profile.copy()
        updated["permissions"] = PermissionMode.YOLO.value
        try:
            client.send("configure", profile=updated, expected_revision=revision)
        except (Rejected, RuntimeError, ValueError, OSError) as error:
            if "profile_boundary_busy" not in str(error) and "unknown field `permissions`" not in str(error):
                raise
        return "Permissions · Auto-allow"
    mode = mode if isinstance(mode, PermissionMode) else PermissionMode.parse(mode)
    # A client without an edition gets public privileges (pinned in test_leftovers_tui).
    if mode not in permission_mode.available(edition):
        raise AutoApproveUnavailable()
    if client.viewer is not None:
        raise ValueError("Changing permissions requires the owner terminal")
    if not revision:
        raise ValueError("An active run profile is required")
    if getattr(client, "auto_allow", False) is True:
        client.auto_allow = False
        try:
            approvals.clear_grants(client, None)
        except (Rejected, RuntimeError, ValueError, OSError) as error:
            raise ValueError(
                f"Standing grants were not cleared while leaving Auto-allow: {error}"
            ) from error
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
    if (account := by_provider(binding)) is not None:
        model_detail = " ".join(filter(None, (model or account.models.default_model, effort, tier)))
        return f"{account.terminal_label} / {model_detail}" if show_provider else model_detail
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
        if not _command_offered(spec.name, edition, pack, workspace):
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
    *, moments: Iterable[Moment] = (), authored: Iterable[str] = (), among: Container[str] | None = None,
) -> Menu:
    """The slash menu for DRAFT; AUTHORED are the commands entered in this session, oldest first.

    AMONG are the names that the asking surface can run; without it, all.
    """
    if not draft.startswith("/"):
        return Menu()
    exact = _LOOKUP.get(draft[1:])
    if exact is not None and not _command_offered(exact.name, edition, pack, workspace):
        # Spelled in full but not in this build: Enter says so instead of filling in another command.
        return Menu()
    moments = tuple(moments)
    specs = [worded(spec, moments) for spec in _COMMANDS
             if (among is None or spec.name in among) and _command_offered(spec.name, edition, pack, workspace)]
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


_OPTIONAL_RPC_ERRORS = (
    Rejected,
    NotImplementedError,
    KeyError,
    TypeError,
    ValueError,
    RuntimeError,
    OSError,
    AttributeError,
)


def _earliest_owner_objective(
    client: Client,
    snapshot: Mapping,
    *,
    min_tail_seq: int | None,
    budget_bytes: int,
) -> tuple[int, str] | None:
    """Return `(seq, formatted_line)` for the earliest owner input before the tail window."""
    if min_tail_seq is not None and min_tail_seq <= 1:
        return None
    earliest: tuple[int, str] | None = None

    def consider(seq: object, text: str) -> None:
        nonlocal earliest
        if type(seq) is not int or (min_tail_seq is not None and seq >= min_tail_seq):
            return
        cleaned = " ".join(text.split())
        if not cleaned:
            return
        if earliest is None or seq < earliest[0]:
            earliest = (seq, cleaned)

    for row in snapshot.get("transcript") or ():
        if not isinstance(row, Mapping) or row.get("kind") != "input":
            continue
        try:
            consider(row.get("seq"), shown_input(row))
        except (KeyError, TypeError, ValueError):
            continue

    has_earlier = ("before" not in snapshot) or (snapshot.get("before") is not None)
    if has_earlier and (earliest is None or earliest[0] > 1) and callable(getattr(client, "send", None)):
        try:
            reply = client.send("events", after=0, limit=LIMITS.client_event_page_rows)
        except _OPTIONAL_RPC_ERRORS:
            reply = None
        events = reply.get("events") if isinstance(reply, Mapping) else None
        if isinstance(events, list):
            for event in events:
                if not isinstance(event, Mapping) or event.get("kind") != "input.received":
                    continue
                payload = event.get("payload")
                if not isinstance(payload, Mapping):
                    continue
                if payload.get("delivery") == "turn_only" and payload.get("from") not in (None, "owner"):
                    continue
                try:
                    text = received_text(event)
                except (KeyError, TypeError, ValueError):
                    raw = payload.get("text")
                    text = raw if isinstance(raw, str) else ""
                consider(event.get("seq"), text)

    if earliest is None:
        return None
    seq, cleaned = earliest
    line = clip_bytes(f"Original objective: #{seq} {public_role('owner')} · {cleaned}", budget_bytes)
    return seq, line


def _prior_checkpoint(client: Client, snapshot: Mapping) -> Mapping | None:
    """Return the latest prior checkpoint mapping from `snapshot` or `owner_view`, if any."""
    for key in ("checkpoint", "prior_checkpoint"):
        candidate = snapshot.get(key)
        if isinstance(candidate, Mapping) and isinstance(candidate.get("summary"), str) and candidate["summary"].strip():
            return candidate
    if callable(getattr(client, "send", None)):
        try:
            latest = client.send("owner_view")
        except _OPTIONAL_RPC_ERRORS:
            latest = None
        candidate = latest.get("checkpoint") if isinstance(latest, Mapping) else None
        if isinstance(candidate, Mapping) and isinstance(candidate.get("summary"), str) and candidate["summary"].strip():
            return candidate
    return None


def _tool_milestones(snapshot: Mapping) -> list[str]:
    """Return up to 8 recent committed tool/file milestones in chronological order."""
    milestones: list[str] = []
    for row in reversed(snapshot.get("transcript") or ()):
        if not isinstance(row, Mapping) or row.get("kind") != "tool":
            continue
        seq = row.get("seq")
        finish = row.get("finish")
        if type(seq) is not int or not isinstance(finish, Mapping):
            continue
        tool_kind = str(row.get("tool_kind") or "tool")
        target = " ".join(str(row.get("target") or "").split())
        outcome = finish.get("outcome")
        suffix = f" ({outcome})" if isinstance(outcome, str) and outcome else ""
        entry = f"#{seq} {tool_kind} · {target}{suffix}" if target else f"#{seq} {tool_kind}{suffix}"
        milestones.append(clip_bytes(entry, LIMITS.slash_excerpt_bytes))
        if len(milestones) == 8:
            break
    milestones.reverse()
    return milestones


def _checkpoint_input(
    client: Client,
    operation: str,
    *,
    summary_bytes_max: int = 8192,
) -> tuple[int, str]:
    view = client.send("owner_view", checkpoint_id=operation)
    if (previous := view["checkpoint"]) is not None:
        return previous["through"], previous["summary"]
    through = view["cursor"]
    snapshot = client.snapshot(at=through)
    switching = operation.startswith("model-switch-")
    source = view.get("checkpoint_source") if not switching else None
    excerpts = []
    passages = []
    min_tail_seq: int | None = None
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
        excerpt = f"#{row['seq']} {public_role(role)} · {' '.join(text.split())}"
        excerpts.append(clip_bytes(excerpt, LIMITS.slash_excerpt_bytes))
        if source is not None:
            passages.append(clip_bytes(excerpt, LIMITS.checkpoint_input_bytes // 8))
        if type(row.get("seq")) is int:
            min_tail_seq = row["seq"]
        if len(excerpts) == 8:
            break
    if not excerpts:
        raise ValueError("No committed conversation to checkpoint")

    original = _earliest_owner_objective(
        client,
        snapshot,
        # The semantic section can displace the tail. Keep the owner's first
        # words independently even when they are among the last eight rows.
        min_tail_seq=None if isinstance(source, Mapping) else min_tail_seq,
        budget_bytes=summary_bytes_max // 4,
    )
    original_line = original[1] if original is not None else None
    excerpts_text = "\n".join([f"Recent conversation excerpts through #{through}", *reversed(excerpts)])
    used_bytes = len(excerpts_text.encode())
    if original_line is not None:
        used_bytes += len(original_line.encode()) + 1

    milestones = _tool_milestones(snapshot)
    milestones_text: str | None = None
    if milestones:
        candidate = "\n".join(["Recent tool milestones:", *milestones])
        milestone_budget = max(0, min(summary_bytes_max // 4, summary_bytes_max - used_bytes - 1))
        if milestone_budget > len(b"Recent tool milestones:") + 1:
            milestones_text = clip_bytes(candidate, milestone_budget)
            used_bytes += len(milestones_text.encode()) + 1

    prior_text: str | None = None
    prior = _prior_checkpoint(client, snapshot)
    if prior is not None:
        # The checkpoint fact itself, picker refreshes and settings changes do
        # not constitute a new exchange. Avoid nesting the same recap forever.
        cutoff = prior.get("through")
        if switching and type(cutoff) is int and not any(
            row.get("kind") in {"input", "message", "tool"} and row.get("seq", 0) > cutoff
            for row in snapshot["transcript"]
        ):
            raise ValueError("No committed conversation to checkpoint")
        lines = [
            line for line in prior["summary"].strip().splitlines()
            if original_line is None or line != original_line
        ]
        body = "\n".join(lines).strip()
        if body:
            prior_through = prior.get("through")
            prior_header = (
                f"Prior checkpoint (through #{prior_through}):"
                if type(prior_through) is int
                else "Prior checkpoint:"
            )
            prior_budget = summary_bytes_max - used_bytes - 1
            body_budget = prior_budget - len(prior_header.encode()) - 1
            if body_budget > 0:
                prior_text = f"{prior_header}\n{clip_bytes(body, body_budget)}"

    sections = [part for part in (original_line, prior_text, milestones_text, excerpts_text) if part]
    record = clip_bytes("\n".join(sections), summary_bytes_max)
    if isinstance(source, Mapping):
        from .checkpoint_handoff import summarize

        record = summarize(
            client, operation, through, source, record, passages,
            original_line, milestones_text, excerpts_text, summary_bytes_max,
        )
    return through, record


def compact(client: Client, operation: str) -> str:
    """Summarize on the selected device or keep bounded excerpts at the committed cursor."""
    if not _identifier(operation):
        raise ValueError("Invalid checkpoint operation")
    # Matches the Rust runtime's checkpoint_summary cap (src/stream.rs).
    through, summary = _checkpoint_input(client, operation, summary_bytes_max=8192)
    summary = clip_bytes(summary, 8192)
    receipt = client.send("checkpoint", id=operation, through=through, summary=summary)
    note = f"Checkpoint #{receipt['seq']} through #{receipt['through']}."
    if summary.startswith("Excerpts only ("):
        return f"{note} {summary.splitlines()[0]}"
    if f"Local recap through #{through} (unverified)" in summary.splitlines():
        return f"{note} Local recap."
    return note


def compact_before_model_switch(client: object) -> str | None:
    """Compact committed conversation context to a checkpoint before switching models or providers.

    Returns the checkpoint receipt line when a new checkpoint was recorded, or ``None`` when
    the client has no snapshot support, the run has no committed conversation yet, or the run
    is already compacted at the current cursor.
    """
    if not callable(getattr(client, "snapshot", None)) or not callable(getattr(client, "send", None)):
        return None
    from uuid import uuid4

    from .client import Rejected

    operation = f"model-switch-{uuid4().hex[:12]}"
    try:
        return compact(client, operation)
    except Rejected as err:
        code = getattr(err, "code", None) or str(err)
        if "checkpoint_out_of_order" in str(code):
            return None
        raise
    except ValueError as err:
        if "No committed conversation to checkpoint" in str(err):
            return None
        raise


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
    from . import approvals
    from .operator import format_preview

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
    from . import subscriptions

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
        for spec in _COMMANDS if _command_offered(spec.name, client.edition, command.pack, workspace)
    }
    return Overlay(grouped_help(rows))


def _views(command: Command, client: Client) -> Overlay:
    from .inline_view_page import page

    return Overlay(page(client, command.rest.split()))


def _results(command: Command, client: Client) -> Overlay:
    from .result_card_page import page

    return Overlay(page(client, command.rest.split()))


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


def _run_plan(command: Command, client: Client) -> Overlay:
    from . import run_plan

    current = run_plan.command(client, command.name, command.rest)
    return Overlay(run_plan.describe(current["plan"]))


def _status(command: Command, client: Client) -> Dock | Overlay:
    """`/status` docks where `/context` does; `--json` has the recorded values."""
    from . import context_summary, session_status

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
    from . import context_panel, context_summary, session_status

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


def _agents_overlay(command: Command, client: Client) -> Overlay | StatusRow:
    if command.rest in ("", "all"):
        return Overlay(_agents(client))
    action, _, name = command.rest.partition(" ")
    if action not in ("enable", "disable") or not name:
        raise ValueError("Usage: /agents [all|enable NAME|disable NAME]")
    if client.viewer is not None:
        raise ValueError("Agent changes require the owner terminal")
    from .plugin_platform.roles import package_role_names, shipped_agents

    view = client.send("owner_view")
    profile, revision = view.get("profile"), view.get("profile_revision")
    if not profile or not revision or profile.get("subagents") != "on":
        raise ValueError("Side agents are off")
    entries = profile.get("agents")
    if entries is None:
        entries = shipped_agents()
    if name in package_role_names(entries):
        raise ValueError("Package agent · /plugins")
    if not any(entry["name"] == name and entry["role"] == "side" for entry in entries):
        raise ValueError("Unknown side agent")
    enabled = action == "enable"
    updated = profile | {"agents": [
        {**entry, "enabled": enabled} if entry["name"] == name else entry for entry in entries
    ]}
    if name == "advisor":
        updated["advisor"] = enabled
    result = client.send("configure", profile=updated, expected_revision=revision)
    if not result["active"]:
        raise ValueError("Agent change was not activated")
    return StatusRow(f"{name} · {action}d · next turn")


def _installed_version() -> str | None:
    version_fn = globals().get("version")
    not_found = globals().get("PackageNotFoundError")
    if version_fn is None or not_found is None:
        from importlib.metadata import PackageNotFoundError, version

        version_fn = version_fn or version
        not_found = not_found or PackageNotFoundError
    try:
        return version_fn("synth-code")
    except not_found:
        return None


def __getattr__(name: str):
    if name in ("PackageNotFoundError", "version"):
        from importlib import metadata

        value = getattr(metadata, name)
        globals()[name] = value
        return value
    if name == "resumable_providers":
        from .agent_incidents import resumable_providers

        globals()[name] = resumable_providers
        return resumable_providers
    if name == "command_offered":
        from .lite_plugins.discovery import command_offered

        globals()[name] = command_offered
        return command_offered
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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


def new_run_name(beside: str) -> str:
    """A name for a new session, of the kind that BESIDE has."""
    return f"code-{uuid4()}" if beside.startswith("code-") else "run-" + uuid4().hex[:RUN_SUFFIX_HEX]


def _new_run(command: Command, client: Client) -> OpenRun:
    """No daemon call here: the terminal opens the run on its worker (SYN-6442)."""
    return OpenRun(RunOpening.NEW, command.rest or ("run-" + uuid4().hex[:RUN_SUFFIX_HEX]))


def _fork(command: Command, client: Client) -> OpenRun:
    """`/fork`: go on from this conversation in a new run. A thread of the app forks into one the app can open."""
    if command.rest:
        return OpenRun(RunOpening.FORK, command.rest)
    named = new_run_name(client.run)
    return OpenRun(RunOpening.FORK, named)


def _pauses(client: Client) -> list[str]:
    """The paused providers that `/resume` lets go on; a viewer cannot."""
    if client.viewer is not None:
        return []
    from .agent_incidents import resumable_providers

    return list(resumable_providers(client.send("owner_view").get("provider_pauses") or ()))


def _resume(command: Command, client: Client) -> Overlay | OpenRun | StatusRow:
    """`/resume RUN` opens a run. Without a run it goes on with this one where it is paused, else it lists the runs."""
    from .unfinished_work import resume_work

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
    from .side_panel import MANAGER_AGENT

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
    from .terminal_plugins import owner_session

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
    from . import subscriptions

    aliases = {
        **subscriptions.BINDINGS,
        "reflection": "reflection-subscription",
        "local": "on-device",
    }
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


def _graph(command: Command, client: Client) -> Overlay:
    require_feature(Feature.NOTEBOOK)
    import json

    from . import notebook_graph_cli

    workspace = bound_workspace(client)
    words = shlex.split(command.rest) if command.rest.strip() else ["status"]
    action = words[0]
    try:
        if action == "init":
            title = " ".join(words[1:]).strip() or None
            result = notebook_graph_cli.init_workspace(workspace, title=title)
        elif action == "status":
            project = notebook_graph_cli.NotebookProject.open(workspace)
            owner_dir = notebook_graph_cli.resolve_owner_dir(project.root, None, create=True)
            result = notebook_graph_cli.graph_status(project, owner_dir)
        elif action == "diff":
            project = notebook_graph_cli.NotebookProject.open(workspace)
            owner_dir = notebook_graph_cli.resolve_owner_dir(project.root, None, create=True)
            result = notebook_graph_cli.compute_diff(project, owner_dir)
        elif action == "node" and len(words) >= 2:
            project = notebook_graph_cli.NotebookProject.open(workspace)
            owner_dir = notebook_graph_cli.resolve_owner_dir(project.root, None, create=True)
            result = notebook_graph_cli.inspect_node(project, owner_dir, words[1])
        else:
            return Overlay("Usage: /graph [init|status|diff|node ID]")
        return Overlay(json.dumps(result, ensure_ascii=True, indent=2))
    except (notebook_graph_cli.GraphCLIError, notebook_graph_cli.ProjectError) as err:
        return Overlay(f"Graph · {refusal_words(str(err))}")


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
    from .composer_failed import FailedAction

    return Failed(FailedAction.parse(command.rest))


def _rerun(command: Command, client: Client) -> FillDraft:
    if client.viewer is not None:
        raise ValueError("Rerun requires the owner terminal")
    from . import plugin_registry
    from .plugin_packages import NOT_INSTALLED
    from .rerun import Installed, Rerun, changes, past_request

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
    from . import approval_summary, approvals, history

    words = command.rest.split()
    if words and words[0] in {"stop", "clear"} and len(words) <= 3:
        return Overlay(approvals.clear_grants(client, *words[1:]))
    if words:
        raise ValueError("Usage: /approvals [stop|clear [TOOL [AGENT]]]")
    listing = approvals.listing(client, history.events(client), include_effect_state=True)
    return Overlay(approval_summary.text(listing))


def _folder(command: Command, client: Client) -> Overlay:
    from . import extra_folder

    return Overlay(extra_folder.command(client, command.rest))


def _off_limits(command: Command, client: Client) -> Overlay:
    from . import off_limits_edit

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    return Overlay(off_limits_edit.command(command.rest, bound_workspace(client).resolve()))


def _model_access(command: Command, client: Client) -> Overlay:
    from . import model_access

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    routes = model_access.routes_of(client.send("snapshot")["model_targets"])
    return Overlay(model_access.command(command.rest, bound_workspace(client), routes))


def _security(command: Command, client: Client) -> Overlay:
    from . import model_access, security_command

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    routes = model_access.routes_of(client.send("snapshot")["model_targets"])
    return Overlay(security_command.command(command.rest, bound_workspace(client), routes))


def _box(command: Command, client: Client) -> Overlay:
    from . import box_command

    return Overlay(box_command.command(command.rest, client))


def _leak(command: Command, client: Client) -> Overlay:
    from . import leak_command

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    return Overlay(leak_command.command(command.rest))


def _auto_approve(command: Command, client: Client) -> Overlay:
    from . import auto_approve_command

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    return Overlay(auto_approve_command.command(command.rest, bound_workspace(client), client.send))


def _sites(command: Command, client: Client) -> Overlay:
    from . import egress_sites_edit

    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    return Overlay(egress_sites_edit.command(command.rest, bound_workspace(client)))


def _settings_apply(command: Command, client: Client) -> Overlay:
    return Overlay(settings_apply(client, command.rest))


def _throttle(command: Command, client: Client) -> Overlay:
    if client.viewer is not None:
        raise ValueError("Only the owner's own window can change this")
    from .bandwidth_governor import handle_throttle_command

    return Overlay(handle_throttle_command(command.rest, state_dir=client.state).status)


def _thread(command: Command, client: Client) -> Overlay:
    from .thread_links import handle_thread_command

    runs = [{"run": run} for run in run_names(client)]
    result = handle_thread_command(
        command.rest,
        state_dir=client.state,
        current_run=client.run,
        workspace=bound_workspace(client),
        known_runs=runs,
        is_viewer=client.viewer is not None,
    )
    return Overlay(result["text"])


def _blocks(command: Command, client: Client) -> Overlay:
    from .terminal_blocks import blocks_handler

    return blocks_handler(command, client)


def _memory(command: Command, client: Client) -> Dock | StatusRow:
    from .memory_command import memory_handler

    return memory_handler(command, client)


def _plugins(command: Command, client: Client) -> Overlay:
    from .terminal_plugins import plugins_handler

    return plugins_handler(command, client)


_COMMANDS = (
    _Spec("help", "", "All commands", ("commands", "?"), handler=_help),
    _Spec("manager", "[MESSAGE|sessions|open N]", "Message Manager or open its sessions", handler=_manager),
    _Spec("exit", "", "Leave; the run goes on", ("quit", "detach"), destructive=True, handler=_action(Action.DETACH)),
    _Spec("portals", "[NAME [PAGE]]", "Pages this run published", handler=_portals),
    _Spec("results", "[NUMBER [open SOURCE|ACTION]]", "Results of connected tools", handler=_results),
    _Spec("views", "[NUMBER|block NUMBER|open NUMBER|close NUMBER]", "Live views in the conversation", handler=_views),
    _Spec("goal", "[TEXT|clear]", "Set the goal for this thread", handler=_run_plan),
    _Spec("plan", "", "Show the current plan and blockers", handler=_run_plan),
    _Spec("status", "[--json]", "Model, context, cost and what is running", handler=_status),
    _Spec("usage", "", "Limits of your connected subscriptions", handler=_action(Action.PICKER)),
    _Spec("angel", "[ACTION [ARGS]]", "Open decisions and results of this session", retain_draft=False, handler=_companion),
    _Spec("keys", "[refresh]", "Access to models, speech and plugins", retain_draft=False, handler=_companion),
    _Spec("plugins", "[ACTION PACK]", "Plugins and their state", retain_draft=False, handler=_plugins),
    _Spec(
        "notebook",
        "search|open|capture|chautauqua|workflow|paper|lean|experiment|decisions|local-store",
        "Search, open, capture or inspect the research notebook",
        handler=_notebook,
    ),
    _Spec("graph", "[init|status|diff|node ID]", "Knowledge graph status and inspection", handler=_graph),
    _Spec("research", "[enable|disable PLUGIN|experiments]", "Research plugins and experiments", handler=_research_lite),
    _Spec("forge", "[list|create|revise|history|inspect|graph]", "Forge records", handler=_research_lite),
    _Spec("rhodes", "[list|submit|status|stream|cancel|export|replay]", "Rhodes experiments", handler=_research_lite),
    _Spec("index", f"[{'|'.join(INDEX_OPERATIONS)}]", "Ask or search your files and sources", handler=_research_lite),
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
    _Spec(
        "throttle",
        "[status|on|low|bg|conserve|strict|off|normal|help]",
        "Limit background bandwidth and process QoS",
        handler=_throttle,
    ),
    _Spec(
        "thread",
        "[links|link RUN [read|message|steer] [--both]|unlink RUN|inbox|send RUN MESSAGE|read RUN]",
        "Permissioned cross-thread links and peer inbox",
        handler=_thread,
    ),
    _Spec("folder", "[add PATH|remove]", "One more folder the agent may write in", ("grant",), handler=_folder),
    _Spec("off-limits", "[add PATH|remove PATH]", "Folders that no agent may read or change", handler=_off_limits),
    _Spec("model-access", "[allow|remove]", "Models that may get this project's code", handler=_model_access),
    _Spec("security", "[PRESET|stop COMPANY|use COMPANY]", "Which companies may get this project's text", handler=_security),
    _Spec("box", "[start [FOLDER]|changes [PATH]|copy|download|package [PROPOSAL.toml]]", "Run this session in a closed box, on a copy of the folder", handler=_box),
    _Spec("auto-approve", "[off|advice REVIEWER|low [until HH:MM] REVIEWER|report]", "A second model looks at what waits for your yes", handler=_auto_approve),
    _Spec("leak", "[COMPANY|block COMPANY|remove-key COMPANY]", "Something got out: who got what, cut it off, replace the key", handler=_leak),
    _Spec("sites", "[add SITE|remove SITE]", "Sites that commands may reach", handler=_sites),
    _Spec("yolo", "", "Write, run, send and spend without asking", handler=_action(Action.PICKER)),
    _Spec(
        "auto-allow",
        "",
        "Auto-approve all requests (testing)",
        ("auto_allow",),
        handler=_action(Action.PICKER),
    ),
    _Spec("providers", "[set PROVIDER ROLE]", "Accounts and which agent uses them", handler=_action(Action.PICKER)),
    _Spec("login", "[status|synth|synth device|codex|local [off]|mcp ID]", "Sign in to Synth, Codex or an MCP server, or use the models of this Mac", handler=_login),
    _Spec("feedback", "MESSAGE", "Send feedback to Synth", retain_draft=False, handler=_feedback),
    _Spec("layout", "[ACTION]", "Layout of the views", handler=_layout),
    _Spec(
        "panels",
        "[list|show ID|hide ID|hide-all|scene NAME|screenshot [ID|--overview]|lua-check PATH]",
        "Panels and saved scenes",
        handler=_panels,
    ),
    _Spec("blocks", "[ID]", "Open a block and its keys", retain_draft=False, handler=_blocks),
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
    _Spec("agents", "[all|enable NAME|disable NAME]", "Side agents or all agent details", handler=_agents_overlay),
    _Spec("context", "[details|--json]", "What fills the context, and what the agent reads", handler=_context_dock),
    _Spec("memory", "[units VALUE|undo|reset|recall on|off [--forget]|remember TEXT]", "What this project remembers", handler=_memory),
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
