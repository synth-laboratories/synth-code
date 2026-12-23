"""Attach by default. New runs require an explicit owner-confirmed bind or Manager plan."""
from __future__ import annotations

import json
import logging
import sys
from contextlib import nullcontext
from functools import partial

from ..agent_labels import NODE_LABELS, agent_name
from ..agent_progress import without_handoff_markers
from ..labels import capital, refusal_words
from ..paste_blob import long_message_parts, upload_blob
from ..runtime_refusal import RuntimeUnreachable
from ..session_command import session_command
from ..terminal_output import print_text
from ..turn_phase import stop_taken
from ..unanswered import UnansweredJournal
from . import CONTEXT_OPERATIONS, MEASUREMENT, MEASUREMENT_OPERATIONS, SOURCE_CONTEXT
from .desktop_agents import (
    NOTICE_KINDS,
    SHIPPED_RECIPIENTS,
    add_briefs,
    agent_progress,
    message_fields,
    message_subagent,
    notice_items,
    progress_fields,
    running_facts,
    send_steer,
    thread_recipients,
    totals_partial,
)
from .desktop_recovery import RECOVERY_ACTIONS, recover
from .desktop_waiting import OwnerQueue, mark_paused, resumable, waiting_rows

_SOURCE = CONTEXT_OPERATIONS if SOURCE_CONTEXT else ()

_MANAGER = ("manager-preview", "manager-start", "manager-send", "manager-thread", "manager-access",
            "manager-agents", "manager-confirm")

_PLUGINS_UI = (
    "plugins-list", "plugins-inspect", "plugins-preview", "plugins-commit",
    "plugins-permissions", "plugins-activity", "plugins-request-access",
)

_AUTH_SESSION = ("auth-session",)
_RESEARCH_LITE = (
    "research-status", "research-toggle", "research-call", "research-experiments",
)
_PORTALS_UI = (
    "portals-list", "portals-frame", "portals-select", "portals-interact", "portals-history",
)

_NOTEBOOK = ("notebook-connection", "notebook-connect", "notebook-disconnect", "notebook-writeup-review")
_TEMPER_DAG = (
    "temper-dag-preview", "temper-dag-authorize", "temper-dag-list", "temper-dag-status",
    "temper-dag-advance", "temper-dag-pause", "temper-dag-resume", "temper-dag-cancel",
    "temper-dag-remove", "temper-dag-retry-preview", "temper-dag-retry-authorize",
)

_MONITOR_READS = {
    "monitor-control-identity": ("monitor.control_identity", "monitor_id"),
    "monitor-control-status": ("monitor.control_status", "subscription_id"),
}


def _monitor_read(client, action, arguments):
    """Read one exact native identity or control receipt through the run owner."""
    if client.viewer is not None:
        raise ValueError("desktop_owner_required")
    method, field = _MONITOR_READS[action]
    if not isinstance(arguments, dict) or arguments.keys() != {field}:
        raise ValueError("invalid_command")
    key = arguments[field]
    if not isinstance(key, str) or not key or len(key.encode()) > 256:
        raise ValueError("invalid_command")
    result = client.send(method, **arguments)
    if not isinstance(result, dict) or result.get("run") != client.run:
        raise ValueError("monitor_control_identity_changed")
    if result.get("missing") is True:
        return result
    scope = result if field == "monitor_id" else result.get("binding")
    if not isinstance(scope, dict) or scope.get(field) != key:
        raise ValueError("monitor_control_identity_changed")
    return result


OPERATIONS = (
    *_MONITOR_READS,
    *_TEMPER_DAG,
    *_MANAGER,
    *_PLUGINS_UI,
    *_AUTH_SESSION,
    *_RESEARCH_LITE,
    *_PORTALS_UI,
    "temper-stream-deploy", "temper-stream-receipt",
    "install-preview", "install", "uninstall", "bind-preview", "bind", "codex-turns", "serve", "app", "disable", "enable", "disconnect",
    "status", "snapshot", "stop", "outbox", "citation", "keys", "keys-refresh", "usage", "reconcile", "plugins", "experimental", "plugin",
    "index-preview", "index-enable", "index-disable", "search", "results", "compare", "compare-harbor", "open", "show", "withdraw",
    "decide", "panels", "display", "present", "detach", "ask", "answer", "defer", "manager", "answers", "ack",
    "submit", "submitted", "preferences", "preference", "history", "remember", "recall",
    "note", "edit-note", "history-preview", "history-permit", "history-withdraw", "plugin-context",
    *_SOURCE,
    *(MEASUREMENT_OPERATIONS if MEASUREMENT else ()),
)


def parsers(parser):
    parser.add_argument("angel_action", choices=OPERATIONS)
    parser.add_argument("--input", dest="angel_input", default="{}", help="JSON object, or - to read from stdin")
    parser.add_argument("--block", dest="angel_block", help="Named display block")
    parser.add_argument("--reopen-saved-thread", action="store_true",
                        help="Reconnect an existing private desktop conversation on selection")


def _reopen_saved_thread(local, *, project=False):
    """One explicit sidebar selection. Never start a run or resume in-flight work."""
    import re
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from .. import installer, runtimes, session
    from . import pairing

    client = local.client
    root = Path.home() / "Library/Application Support/Synth Code/Threads"
    if client.viewer is not None or client.state != session.state_for(local.workspace):
        raise ValueError("invalid_saved_thread")
    if local.workspace.is_relative_to(root) or not project:
        if (local.workspace != root / client.run
                or not re.fullmatch(r"code-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", client.run)):
            raise ValueError("invalid_saved_thread")
    elif not re.fullmatch(r"code-[A-Za-z0-9][A-Za-z0-9_.-]{0,89}", client.run):
        raise ValueError("invalid_saved_thread")
    try:
        pairing.verify_runtime(local)
        return
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
        pass

    with installer.command_guard():
        journal = client.state / "journal.sqlite"
        if not journal.is_file() or journal.resolve() != journal or runtimes.journal_busy(client.state):
            raise ValueError("saved_thread_unavailable")
        try:
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                # The TUI stores Manager and its delegated tasks alongside the Core thread.
                runs = db.execute("SELECT run FROM runs WHERE run NOT GLOB 'mgr-*' LIMIT 2").fetchall()
                saved = db.execute("SELECT 1 FROM profiles WHERE run=? LIMIT 1", (client.run,)).fetchone()
                if runs != [(client.run,)] or not saved:
                    raise ValueError("invalid_saved_thread")
        except sqlite3.Error as error:
            raise ValueError("saved_thread_unavailable") from error
        session.connect_runtime(client, local.workspace)


def run(client, workspace, *, angel_action, angel_input, angel_block, offline=False, reopen_saved_thread=False):
    from ..cli import CliInputError
    from . import bridge, display, owner, pairing
    from .index_setup import IndexSetupRefused
    from .state import Session
    from .storage import Local, canonical, decode

    try:
        if offline and angel_action in {"keys-refresh", "reconcile"}:
            raise ValueError("offline")
        if angel_action == "auth-session":
            from ..auth_session.pipe import run_pipe_operation, serve_pipe_session

            if angel_block:
                raise ValueError("invalid_command")
            if angel_input == "-":
                serve_pipe_session(sys.stdin.buffer, sys.stdout.buffer)
                return
            code = run_pipe_operation(angel_input.encode("utf-8"), sys.stdout.buffer)
            if code != 0:
                raise SystemExit(code)
            return
        local = Local(client, workspace)
        if reopen_saved_thread:
            if angel_action != "app" or not offline:
                raise ValueError("invalid_saved_thread")
            _reopen_saved_thread(local)
        if angel_action == "app":
            app(local, sys.stdin.buffer, sys.stdout.buffer)
            return
        if angel_action == "serve":
            bridge.serve(local)
            return
        if angel_action == "display":
            pairing.attach(local)
            if not angel_block:
                raise ValueError("block_required")
            display.follow(Session(local), angel_block)
            return
        raw = sys.stdin.buffer.read(65537) if angel_input == "-" else angel_input.encode()
        if len(raw) > 65536 or angel_block:
            raise ValueError("invalid_command")
        from .automation_rpc import STREAM_RPC_ACTIONS, dispatch_stream_rpc

        arguments = decode(raw)
        if angel_action in _TEMPER_DAG:
            from .temper_dag_owner import dispatch_dag_owner_rpc

            result = dispatch_dag_owner_rpc(local, angel_action, arguments)
        elif angel_action in _MONITOR_READS:
            result = _monitor_read(client, angel_action, arguments)
        elif angel_action in STREAM_RPC_ACTIONS:
            result = dispatch_stream_rpc(local, angel_action, arguments)
        elif angel_action in _RESEARCH_LITE:
            from ..research_lite import dispatch_owner_command

            result = dispatch_owner_command(local, angel_action, arguments)
        else:
            result = owner.execute(local, angel_action, arguments)
        print_text(canonical(result).decode())
        if angel_action == "index-preview":
            turn_on = session_command(client, workspace, "side-angel", "index-enable")
            print_text(f"Turn it on: {turn_on}", file=sys.stderr)
    except RuntimeUnreachable:
        raise  # It names what is not running and the command that starts it.
    except IndexSetupRefused as refused:
        raise CliInputError(refused.code, index_refusal(client, workspace, refused)) from refused
    except (KeyError, TypeError, ValueError, OSError, EOFError, RuntimeError) as error:
        code = bridge.refusal(error)
        detail = capital(refusal_words(code))
        if code in _INDEX_OFF:
            detail += f"\nTurn it on: {session_command(client, workspace, 'side-angel', 'index-preview')}"
        raise CliInputError(code, detail) from error


_INDEX_OFF = frozenset({"index_disabled", "index_revoked"})


def index_refusal(client, workspace, refused):
    """Why the Local Index stays off, with a whole command for each file a person can choose."""
    lines = [f"Local Index · {refusal_words(refused.code)}"]
    lines += [
        session_command(client, workspace, "side-angel", "index-preview", "--input", json.dumps({"path": path}))
        for path in refused.paths
    ]
    return "\n".join(lines)

_DESKTOP = frozenset({
    "desktop-draft", "desktop-thread", "desktop-send", "desktop-manager", "desktop-agent-send",
    "desktop-playbook", "desktop-agent-stop", "desktop-job-stop", "desktop-cancel", "desktop-steer", "desktop-decision", "desktop-options", "desktop-setting",
    "desktop-memory", *RECOVERY_ACTIONS,
})
_APP_ACTIONS = frozenset({
    *_TEMPER_DAG,
    *_DESKTOP, "desktop-resume", "desktop-automation", "automation-action",
    "temper-stream-deploy", "temper-stream-receipt",
    *_MANAGER,
    *_PLUGINS_UI,
    *_AUTH_SESSION,
    *_RESEARCH_LITE,
    *_PORTALS_UI,
    *_NOTEBOOK,
    "snapshot", "answer", "defer", "panels", "present", "detach", "manager", "stop", "submit", "submitted",
    "preferences", "preference", "keys", "usage", "open", "decide", "show", "search", "results", "recall",
    *_SOURCE, *(("window-review",) if SOURCE_CONTEXT else ()),
})


def _floating_panels(client, frame):
    """Only the inherited owner pipe can obtain the current run's projection path."""
    from ..surface_runtime import refresh_session_panels

    if not frame.get("epoch") or frame["binding"].get("status") not in {"active", "unbound"}:
        return
    try:
        directory = refresh_session_panels(client, frame["binding"])
    except (OSError, RuntimeError, ValueError):
        # An unavailable panel must clear the old view without disconnecting Manager.
        frame["panel_state"] = "unavailable"
        return
    if directory is not None:
        frame["panel_directory"] = str(directory)


def _desktop_swarms(events):
    """Read local dispatch facts only. Never start, poll or fetch a hosted job."""
    rows = {}
    by_turn = {}
    for event in events:
        data = event["payload"]
        kind, turn = event["kind"], event.get("turn")
        if kind == "turn.reserved" and data.get("role") == "swarm-dispatch":
            uid = "dispatch-" + str(event["seq"])
            by_turn[turn or data["id"]] = uid
            rows[uid] = {"id": uid, "name": f"Swarm dispatch #{event['seq']}",
                         "group": "swarm", "status": "Dispatching"}
        elif kind == "turn.finished" and turn in by_turn:
            state = data["outcome"]["kind"]
            rows[by_turn[turn]]["status"] = "Dispatched" if state == "completed" else _member_word(state)
        elif (kind == "source.fact" and data.get("source") == "native-swarms"
              and data.get("dialect") == "swarms" and data.get("kind") == "swarms.result.recorded"):
            body = data.get("payload", {}).get("summary")
            if not isinstance(body, str) or len(body) > 65536:
                continue
            try:
                record = json.loads(body)
            except (ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            remote, state = record.get("remote_run"), record.get("state")
            if not isinstance(remote, str) or not remote or not isinstance(state, str):
                continue
            if not state.replace("_", "").isalpha() or len(state) > 32:
                continue
            uid = "swarm-" + str(event.get("cause") or event["seq"])
            rows[uid] = {"id": uid, "name": f"Swarm #{event['seq']}", "group": "swarm",
                         "status": _member_word(state)}
    return list(rows.values())[-16:]


# A side agent that runs nothing. Whether it wakes by itself is one word on both clients.
_IDLE = frozenset({"Ready", "Waiting for a decision"})


def _member_word(state: str) -> str:
    """The word the terminal's lists have for a state the runtime or the swarm service names."""
    from synth_code_plugins.subagents.agent_rows import standing_of

    label = NODE_LABELS.get(state, state.replace("_", " ").capitalize())
    standing = standing_of(label)
    return standing.value if standing is not None else label


def _desktop_agent_settings(rows, targets, events, activity=None):
    """Native Synth Code owns these nodes even when inference uses a different provider."""
    from ..subscriptions import tier_label

    turns = {event["payload"]["role"]: event["payload"] for event in events
             if event["kind"] == "turn.reserved" and event["payload"].get("role")}
    for row in rows:
        uid = row["id"]
        snapshot = (activity or {}).get(uid) or {}
        turn = turns.get(uid, {})
        # Only supplement a snapshot with the same turn's recorded settings.
        if snapshot and snapshot.get("turn") != turn.get("id"):
            turn = {}
        turn = {**turn, **{key: value for key, value in snapshot.items() if value is not None}}
        target = targets.get(uid, {})
        if row["group"] == "side" and uid == "side":
            target = targets.get("advisor") or target
        # A finished worker must not inherit later changes to Core's configuration.
        active = snapshot.get("phase") in {"running", "stopping", "awaiting_approval"}
        if row["group"] == "side" and not active:
            config = target or turn
        else:
            config = turn if turn.get("model") else target
        model = config.get("model")
        row["settings"] = {
            "model": model or "—",
            "effort": (config.get("effort") or "default") if model else "—",
            "service_tier": tier_label(config.get("service_tier"), {"tier": "standard"}) if model else "—",
            "harness": config.get("harness") or turn.get("harness") or "Synth Code",
        }


def _desktop_agents(client, owner, events, targets=None, delegation=None, progress=None):
    """Use the terminal's edition gate, profile roster and node lifecycle."""
    from ..agent_panels import agent_panels
    from ..agent_state import AgentState
    from ..edition import SubagentsPack, side_agents_available

    if not side_agents_available(client.edition, SubagentsPack.of(owner["profile"])):
        return []
    from synth_code_plugins.subagents.member_waits import APPROVAL_NEEDED
    panels = agent_panels({}, client.edition)
    panels.restore_snapshot(owner["profile"], [])
    lifecycle = AgentState()
    lifecycle.configure(owner["profile"])
    parents, starts, automatic = {}, {}, set()
    for event in events:
        lifecycle.observe(event)
        kind, data = event["kind"], event["payload"]
        if kind == "node.opened":
            parents[data["node"]] = data.get("parent") or "core"
        if kind == "turn.reserved" and event.get("at"):
            turn = event.get("turn") or data["id"]
            starts[turn] = event["at"]
            trigger = data.get("trigger") or {}
            if (trigger.get("cause") or {}).get("kind") == "system":
                automatic.add(turn)
        if kind in {"node.opened", "node.status", "node.closed", "turn.reserved", "turn.finished",
                    "tool.started", "tool.finished", "turn.cancel_requested", "side_digest.skipped_unchanged",
                    "delegation.refused", "agent.stalled", "agent.resumed", "tool.approval_pending",
                    "effect.approved", "effect.denied", "effect.deferred", "effect.superseded", "effect.invalidated"}:
            panels.observe(event)
        elif kind == "step.answered":
            panels.progress.observe(event)  # names the file a call works on
    # The owner snapshot is authoritative even if a turn began before the history window.
    panels.restore_snapshot(owner["profile"], owner["side_activity"], nodes=tuple(owner["nodes"]))
    if delegation is not None:
        if (status := panels.delegation_status()) is not None:
            label, recovery = status
            delegation["delegation_status"] = {"label": label, "recovery": recovery}
    activity_by_role = {}
    for fact in owner["side_activity"]:
        key = lifecycle.keys.get(fact["role"], fact["role"])
        activity_by_role.setdefault(key, fact)
    rows = []
    nodes = {node["id"]: node for node in owner["nodes"]}
    for uid, agent in panels.agents.items():
        if agent.group == "side" and (agent.closed or not agent.enabled):
            continue
        started = starts.get(agent.turn) if agent.group == "side" else (
            agent.started_at.isoformat() if agent.started_at else None
        )
        activity = agent.activity
        if not activity and agent.group == "side" and agent.turn in automatic:
            activity = "Checking in"
        # The row says `Running` beside it.
        activity = activity.removeprefix("Running · ")
        fields = {} if progress is None else {"progress": progress_fields(agent, uid, progress)}
        if fields and agent.failure:
            fields["progress"].setdefault("check", agent.failure)
        rows.append({"id": uid, "name": agent.name[:100], "group": agent.group,
                     "parent": nodes.get(uid, {}).get("parent") or parents.get(uid, "core"),
                     "started": started, "elapsed_ms": agent.elapsed_ms,
                     "activity": (activity if agent.state == "Running" else agent.doing())[:160],
                     "status": agent.standing, "goal": agent.goal[:400],
                     "result": (agent.failure or agent.result or agent.last_inference_summary)[:1200],
                     **fields})
    # An opening event may be older than the conversation window.
    for uid, node in nodes.items():
        if uid in panels.agents or node["class"] not in {"subagent", "side"}:
            continue
        if node["class"] == "side" and node["state"] == "closed":
            continue
        rows.append({"id": uid, "name": uid, "parent": node["parent"],
                     "group": "subagents" if node["class"] == "subagent" else "side",
                     "status": _member_word(node["state"]),
                     "goal": "", "result": ""})
    if any(event["kind"] == "run.finished" for event in events):
        rows = [row for row in rows if row["group"] != "side"]
    lifecycle.restore(owner.get("automation"))
    _desktop_agent_settings(rows, targets or {}, events, activity_by_role)
    sides, tasks = [], []
    for row in rows:
        side = row["group"] == "side"
        if side and row["status"] in _IDLE:
            row["status"] = "Watching" if lifecycle.watches(row["id"]) else "Ready"
        row["lifecycle"] = {**(lifecycle.detail(row["id"]) if side else {}),
                            **running_facts(activity_by_role.get(row["id"], {}))}
        if progress is not None and not side:
            ended = nodes.get(row["id"], {}).get("state", "open") != "open"
            row |= message_fields(progress, row["id"], row["lifecycle"].get("turn"), ended=ended)
        (sides if side else tasks).append(row)
    # Heavy fan-out must not displace the side agents.
    remaining = 64 - len(sides)
    # The newest members are kept, and a member that waits for the owner is never the one left out.
    tasks.sort(key=lambda row: row["status"] == APPROVAL_NEEDED)
    return sides[:64] if remaining <= 0 else sides + tasks[-remaining:]


def _desktop_turn_status(outcome, fault, plugin=None):
    if outcome == "cancelled" and plugin:
        return f"Cancelled · {plugin} access revoked"
    # Provider diagnostics (`cause`) may include private request data. The label is the runtime's own sentence.
    if outcome == "failed" and isinstance(fault, dict):
        if fault.get("code") == "signed_out":
            return "Sign in required"
        if fault.get("code") == "usage_limit_exceeded":
            return "Usage limit reached"
        from ..policy_config import classify_policy_fault

        policy_label = classify_policy_fault(fault)
        if policy_label is not None:
            return policy_label
        if isinstance(fault.get("label"), str):
            from ..turn_failure import turn_failure_label

            # The state word stands first: the app offers the last message again beside it.
            return f"Failed · {turn_failure_label({'fault': fault})}"
    return str(outcome or "Finished").replace("_", " ").capitalize()


def _desktop_live(local, cursor, active):
    """Share one transient TUI stream for the lifetime of this owner pipe."""
    from ..transcript_frames import LiveTranscript
    from ..wire import FrameType, WireRefusal, decode_frame

    if not hasattr(local, "desktop_subscription"):
        local.desktop_subscription = local.client.subscribe(after=cursor)
        local.desktop_stream = LiveTranscript()
    stream = local.desktop_stream
    for raw in local.desktop_subscription.drain():
        decoded = decode_frame(raw)
        if isinstance(decoded, WireRefusal):
            stream.reset()
            continue
        if decoded.type == FrameType.LIVE:
            stream.observe(decoded.body["frame"], cursor)
        elif decoded.type == FrameType.EVENT:
            stream.commit(decoded.body["event"])
        elif decoded.type in (FrameType.RESYNCING, FrameType.DISCONNECTED):
            stream.reset()
    return [{"recipient": active[turn], "role": "agent", "text": "".join(value.parts)[:8000]}
            for (turn, _), value in stream.messages.items() if turn in active and value.parts][:4]


def _plugin_context(card) -> tuple[str, ...]:
    """Package and source path a plugin read asks for, from the card's request body."""
    if card.source_action != "plugin_read":
        return ()
    try:
        body = json.loads(card.content)
    except (TypeError, ValueError, RecursionError):
        return ()
    if not isinstance(body, dict):
        return ()
    fields = (body.get("package"), body.get("version"), body.get("source_path"))
    package, version, path = (value if isinstance(value, str) else "" for value in fields)
    package = f"{package} {version}".strip() if version else package
    return (package, path) if path else ((package,) if package else ())


def _closed_approvals(local) -> set[tuple[str, str]]:
    """Replaced cards the owner closed in this companion session; kept on LOCAL like the coordinator."""
    if not hasattr(local, "approval_closed"):
        local.approval_closed = set()
    return local.approval_closed


def _revoked_approvals(local, events=()) -> set[str]:
    """Effects whose plugin grant the owner revoked (`effect.invalidated {reason: grant_revoked}`), on LOCAL."""
    if not hasattr(local, "approval_revoked"):
        local.approval_revoked = set()
    from collections.abc import Mapping

    for event in events:
        if not isinstance(event, Mapping) or event.get("kind") != "effect.invalidated":
            continue
        payload = event.get("payload")
        if (isinstance(payload, Mapping) and payload.get("reason") == "grant_revoked"
                and isinstance(payload.get("effect"), str)):
            local.approval_revoked.add(payload["effect"])
    return local.approval_revoked


def _superseded_approvals(local, events=()) -> set[str]:
    """Effects the runtime settled as replaced (`effect.superseded`), folded from EVENTS onto LOCAL."""
    if not hasattr(local, "approval_superseded"):
        local.approval_superseded = set()
    from collections.abc import Mapping

    for event in events:
        if not isinstance(event, Mapping) or event.get("kind") != "effect.superseded":
            continue
        payload = event.get("payload")
        if isinstance(payload, Mapping) and isinstance(payload.get("effect"), str):
            local.approval_superseded.add(payload["effect"])
    return local.approval_superseded


_APPROVAL_REFUSED_WORDS = {"stale": "request changed", "superseded": "replaced by a newer request"}


def _replaced_tool_row(target, path) -> str:
    """`Replaced · Replace file · statement.txt`: the terminal's `• Replaced Replace file · statement.txt`."""
    from ..approvals import REPLACED_TITLE, effect_target_label

    tool = str(target or "").replace("_", " ").strip().capitalize() or "Tool call"
    name = effect_target_label(path) if isinstance(path, str) and path else ""
    return " · ".join(part for part in (REPLACED_TITLE, tool, name) if part)


def _approval_refused_row(data, labels) -> str | None:
    """`Approval refused · statement.txt · request changed` for a stale or replaced approve."""
    from ..approvals import effect_target_label

    words = _APPROVAL_REFUSED_WORDS.get(str(data.get("reason")))
    proposal = data.get("proposal")
    target = labels.target(proposal) if isinstance(proposal, str) else ""
    name = effect_target_label(target) or target
    if words is None or not name:
        return None
    return f"Approval refused · {name} · {words}"


def _revoked_read_row(data, context) -> str:
    """`Revoked · invoice-reconcile · read · invoices.csv`; the plugin and file when known."""
    package = data.get("package") if isinstance(data.get("package"), str) else ""
    path = context[-1] if len(context) > 1 else ""
    name = path.rsplit("/", 1)[-1] if path else ""
    return " · ".join(part for part in ("Revoked", package or (context[0] if context else ""),
                                        "read" if name else "", name) if part) or "Revoked"


def _desktop_approval(client, owner, decision=None, coordinator=None, closed=None, superseded=None,
                      revoked=None, installs=None):
    """The focused approval card, or settle DECISION on it. INSTALLS takes the pack that it switches on.

    SUPERSEDED and REVOKED hold the effects the runtime settled (`effect.superseded`,
    `effect.invalidated`); those cards close themselves and a decision on one is refused as changed.
    """
    from ..approvals import ApprovalQueue, ApprovalScope, installing_with
    from ..edition import BUILD_EDITION, Edition
    from ..standing_approvals import button_label
    from ..structured_approvals import (
        ApprovalAudience,
        ApprovalChoice,
        ApprovalContractError,
        ApprovalCoordinator,
        ApprovalDecision,
        build_effect_preview,
    )

    if not owner.get("pending_effects") and decision is None:
        return None
    # A card the runtime settles (replaced, revoked) closes itself and the next one is focused, as in
    # the terminal; the conversation keeps the Replaced / Revoked row.
    queue = ApprovalQueue()
    if closed is not None:
        queue.closed = closed
    if superseded is not None:
        queue.superseded = set(superseded)
    if revoked is not None:
        queue.revoked = set(revoked)
    queue.sync(client)
    run_id = getattr(client, "run", None) or owner.get("run") or "local-owner"
    raw_edition = getattr(client, "edition", None) or BUILD_EDITION
    edition = raw_edition if isinstance(raw_edition, Edition) else Edition(raw_edition)
    audience = ApprovalAudience.OWNER if getattr(client, "viewer", None) is None else ApprovalAudience.VIEWER

    if decision is None:
        card = queue.focused
        if card is None:
            return None
        from .desktop_effects import effect_label
        from .review_request import review_facts

        preview = build_effect_preview(card, run_id=run_id, edition=edition, audience=audience)
        exists = None if card.source_action else card.before is not None
        label = effect_label(card.source_action, card.path, exists=exists, context=_plugin_context(card))
        wire = preview.to_desktop_dict() | label.to_wire() | review_facts(card, len(queue.cards) - 1)
        if ApprovalChoice.GRANT_TOOL.value in preview.allowed_choices:
            wire["standing_label"] = button_label(card.source_tool)
        if card.fault is None and (read := card.read_label) is not None:
            # `invoice-reconcile · read · invoices.csv`; the request JSON stays in the review details.
            wire |= {"action_label": "", "target_label": read}
        if (automation := card.automation) is not None:
            wire |= {"action_label": automation.title, "target_label": automation.label}
        if card.asked_by:
            wire["action_label"] = " · ".join(filter(None, (card.asked_by, wire["action_label"])))
        return wire

    required_keys = {"epoch", "effect", "digest", "choice"}
    optional_keys = {"reviewed_pages", "scope", "client_id"}
    if not isinstance(decision, dict) or not required_keys.issubset(decision) or not set(decision).issubset(
        required_keys | optional_keys
    ):
        raise ApprovalContractError("approval_changed", "unexpected decision payload keys")
    target_effect = decision["effect"]
    target_digest = decision["digest"]
    choice = decision["choice"]
    if not isinstance(target_effect, str) or not isinstance(target_digest, str) or not isinstance(choice, str):
        raise ApprovalContractError("approval_changed", "effect, digest, and choice must be strings")

    card = next((item for item in queue.cards if item.effect == target_effect), None)
    if card is None or card.digest != target_digest:
        raise ApprovalContractError("approval_changed", "pending effect or digest changed")
    if choice == "close":
        raise ApprovalContractError("approval_invalid_decision", "a settled request closes itself")

    preview = build_effect_preview(card, run_id=run_id, edition=edition, audience=audience)
    raw_scope = decision.get("scope")
    if raw_scope is None:
        if choice == ApprovalChoice.GRANT_TOOL.value:
            scope = ApprovalScope.TOOL
        elif choice == ApprovalChoice.GRANT_ALL.value:
            scope = ApprovalScope.ALL
        else:
            scope = ApprovalScope.ONCE
    else:
        try:
            scope = ApprovalScope(raw_scope)
        except ValueError as error:
            raise ApprovalContractError("approval_invalid_decision", f"unknown scope: {raw_scope!r}") from error

    raw_reviewed = decision.get("reviewed_pages", ())
    if not isinstance(raw_reviewed, (list, tuple)) or not all(type(p) is int and p >= 1 for p in raw_reviewed):
        raise ApprovalContractError("approval_invalid_decision", "reviewed_pages must be positive integers")
    client_id = decision.get("client_id", "desktop")
    if not isinstance(client_id, str) or not client_id:
        raise ApprovalContractError("approval_invalid_decision", "client_id must be non-empty str")

    approval_decision = ApprovalDecision(
        decision_kind=preview.decision_kind,
        run_id=run_id,
        effect_id=target_effect,
        digest_sha256=target_digest,
        choice=choice,
        scope=scope,
        audience=audience,
        edition=edition,
        client_id=client_id,
        reviewed_pages=tuple(sorted(set(raw_reviewed))),
    )
    active_coordinator = coordinator if coordinator is not None else ApprovalCoordinator()
    with nullcontext() if installs is None else installing_with(installs.approve):
        event = active_coordinator.settle(client, preview, approval_decision)
    return {"status": event.status, "recorded": event.recorded, "settlement": event.to_dict()}


def _desktop_requeued(events):
    """Collapse a refused steer only when its replacement is in this journal window."""
    received = {}
    quarantined = {}
    hidden = set()
    for event in events:
        kind, data = event["kind"], event["payload"]
        identity = data.get("id")
        key = (event.get("turn"), data.get("operation"))
        if kind == "input.received" and data.get("from") == "owner" and data.get("target") == "core":
            received[identity] = event["seq"]
        elif kind == "input.quarantined" and data.get("delivery") == "turn_only" and all(key):
            quarantined[key] = (identity, event["seq"])
        elif kind == "turn.steer_refused" and key in quarantined:
            original, seq = quarantined[key]
            replacement = data.get("requeued_as")
            if replacement and replacement != original and replacement in received:
                hidden.add(seq)
                if original in received:
                    hidden.add(received[original])
    return hidden


def _desktop_role(role):
    return "side" if role == "advisor" else role


def _desktop_playbook(client, owner, args):
    """Read the same revision pair as F2. The caller supplies no paths or bodies."""
    from ..side_panel import ADVISOR_AGENT

    if set(args) != {"epoch", "role", "revision", "compare"}:
        raise ValueError("invalid_playbook_request")
    role = args["role"]
    newer, older = args["revision"], args["compare"]
    if not isinstance(role, str) or any(type(n) is not int or n < 0 for n in (newer, older)):
        raise ValueError("invalid_playbook_request")
    if not any(row["group"] == "side" and row["id"] == role for row in _desktop_agents(client, owner, [])):
        raise ValueError("side_agent_unavailable")
    name = ADVISOR_AGENT if role == "side" else role
    history = client.playbook(name)
    if history.agent != name:
        raise ValueError("playbook_agent_changed")
    numbers = [r.revision for r in history.revisions]
    if not numbers and not newer and not older:
        return {"role": role, "revisions": [], "revision": 0, "compare": 0, "body": ""}
    if not newer and numbers:
        newer = numbers[-1]
    if newer not in numbers or (older and (older >= newer or older not in numbers)):
        raise ValueError("playbook_revision_changed")
    revision = history.revisions[numbers.index(newer)]
    body = revision.body
    if older:
        from synth_code_plugins.subagents.playbook_view import PlaybookView, RevisionPair

        pair = PlaybookView(history)
        pair.pair = RevisionPair(numbers.index(older), numbers.index(newer))
        body = "\n".join(pair.diff())
    return {"role": role, "revisions": numbers, "revision": newer, "compare": older,
            "author": revision.author, "body": body}


def _stop_agent(client, owner, role, turn):
    # Re-resolve on the attached owner snapshot. Never fall back to the current
    # Core turn, or to the next turn on the same agent after a refresh.
    if not isinstance(role, str) or not isinstance(turn, str) or not turn or role == "core":
        raise ValueError("invalid_agent_turn")
    active = next((row for row in _desktop_agents(client, owner, []) if row["id"] == role), None)
    if active is None or active.get("lifecycle", {}).get("turn") != turn:
        raise ValueError("desktop_turn_changed")
    if not stop_taken(client.send("cancel", id=turn)):
        raise ValueError("desktop_turn_changed")


def _desktop_active(events, recipients=SHIPPED_RECIPIENTS):
    active = {}
    for event in events:
        turn = event.get("turn")
        if not turn:
            continue
        if event["kind"] == "turn.reserved":
            role = _desktop_role(event["payload"].get("role"))
            if role in recipients:
                active[turn] = role
        elif event["kind"] == "turn.finished":
            active.pop(turn, None)
    return active


def _desktop_active_since(events, active):
    """When each open turn began, by its own record. A turn without a time is left out."""
    return {event["turn"]: event["at"] for event in events
            if event["kind"] == "turn.reserved" and event.get("turn") in active and event.get("at")}


def _desktop_bound_history(snapshot, run, cursor):
    history = snapshot.get("history")
    if isinstance(history, dict) and history.get("run") == run and history.get("cursor") == cursor:
        return history
    return None


def _desktop_steering(events, active, reservations, saved):
    from ..history_wire import OwnerSteerStatus, owner_steer_record, owner_steer_snapshot
    from ..turn_phase import owner_steering

    terminal = {
        OwnerSteerStatus.DELIVERED, OwnerSteerStatus.NOT_DELIVERED,
        OwnerSteerStatus.WITHDRAWN, OwnerSteerStatus.UNKNOWN,
    }
    records = {}
    stopping = set()
    for event in events:
        if event["kind"] == "turn.cancel_requested":
            stopping.add(event.get("turn"))
        if (record := owner_steer_record(event)) is not None:
            key = record.turn, record.operation
            if key not in records or records[key].status not in terminal:
                records[key] = record
    for record in owner_steer_snapshot(saved):
        key = record.turn, record.operation
        prior = records.get(key)
        if (
            prior is None or prior.status is OwnerSteerStatus.PENDING
            or (prior.status is OwnerSteerStatus.CLAIMED and record.status in terminal)
        ):
            records[key] = record
    next_step = None
    core = [turn for turn, role in active.items() if role == "core"]
    if len(core) == 1 and core[0] not in stopping:
        for event in reservations if reservations is not None else events:
            if event["kind"] == "turn.reserved" and event.get("turn") == core[0]:
                next_step = owner_steering(event["payload"])
                break
    return next_step, [record.to_dict() for record in records.values()]


def _desktop_control(client, owner, turn, text=None, operation=None, *, reservations=None):
    after = max(0, owner["cursor"] - 180)
    events = []
    for _ in range(12):
        page = client.page(after)
        if not page or page[0]["seq"] != after + 1:
            break
        events.extend(page)
        after = page[-1]["seq"]
        if after >= owner["cursor"]:
            break
    if not events or events[-1]["seq"] != owner["cursor"]:
        raise ValueError("desktop_turn_changed")
    active = _desktop_active(reservations if reservations is not None else events)
    if (
        not isinstance(turn, str) or active.get(turn) != "core"
        or (text is not None and any(
            event.get("turn") == turn and event["kind"] in {"turn.cancel_requested", "turn.finished"}
            for event in events
        ))
    ):
        raise ValueError("desktop_turn_changed")
    if text is None:
        if not stop_taken(client.send("cancel", id=turn)):
            raise ValueError("desktop_turn_changed")
    else:
        return send_steer(client, turn, text, operation)


def _desktop_assignment(text):
    """Only explicit assignments to an existing named role can switch recipient."""
    from .team import instruction

    intent = instruction(text)
    if intent is None or intent.action != "assign":
        return "manager", text
    target = {"advisor": "side", "visualizer": "visualizer"}.get(intent.target)
    return (target, intent.text) if target else ("manager", text)


def _direct_quiet(events, data):
    """Only report a silent response to a matching explicit owner message."""
    turn = data.get("turn")
    if not turn or data.get("outcome") != "quiet":
        return False
    for event in reversed(events):
        row = event["payload"]
        if event["kind"] != "turn.reserved" or (event.get("turn") or row.get("id")) != turn:
            continue
        trigger = row.get("trigger") or {}
        if (trigger.get("cause") or {}).get("kind") != "input" or row.get("role") != data.get("role"):
            return False
        return any(e["kind"] == "input.received" and e["seq"] == trigger.get("seq")
                   and e["payload"].get("from") == "owner" and e["payload"].get("target") == row["role"]
                   for e in events)
    return False


def _desktop_model_settings(targets):
    """Project effective settings from the owner snapshot without querying providers."""
    from ..subscriptions import tier_label

    result = {}
    for role in ("core", "manager"):
        target = targets.get(role) or (targets.get("side") if role == "manager" else None)
        if not target or not target.get("model"):
            continue
        result[role] = {
            "model": target["model"],
            "speed": tier_label(target.get("service_tier"), {"tier": "standard"}),
            "effort": target.get("effort") or "default",
        }
        if target.get("effort"):
            result[role]["effective_effort"] = target["effort"]
    return result


def _picker_result(function, *args):
    # The owner pipe already runs off the UI thread.
    from concurrent.futures import Future

    result = Future()
    result.set_result(function(*args))
    return result


def _verified_target(target):
    from .. import subscriptions
    provider, model = target.get("provider"), target.get("model")
    if not model or provider not in subscriptions.BINDINGS.values():
        return False
    if model not in target.get("supported_model_ids", [provider]):
        return False
    if provider == subscriptions.INKLING:
        return target.get("effort") is None
    # `supported_model_ids` is the runtime's list, which names models newer than this version. The
    # runtime checked their effort when it was chosen.
    details = subscriptions.available_models(provider).get(model)
    return details is None or not target.get("effort") or target["effort"] in details["efforts"]


def _agent_options(local, owner, targets, action, args):
    from .. import model_refresh, subscriptions
    from .storage import canonical, digest

    apply = action == "desktop-setting"
    if set(args) != ({"epoch", "field"} | ({"revision", "value"} if apply else set())):
        raise ValueError("invalid_arguments")
    client = local.client
    revision = digest(canonical([client.run, args["epoch"], owner["profile_revision"], targets]))
    if apply and revision != args["revision"]:
        raise ValueError("desktop_settings_changed")
    choices, catalogs, reasons = [], {}, []
    tiers, providers = [], []
    labels = {"chatgpt-subscription": "ChatGPT", subscriptions.INKLING: "Synth"}
    for provider, ids in targets["core"].get("supported_by_provider", {}).items():
        try:
            if provider == "chatgpt-subscription" and subscriptions.codex().state != "Connected":
                reasons.append("ChatGPT sign-in required")
                continue
            kept = model_refresh.kept_models(client, provider)
            models = {name: row for name, row in kept.items() if name in ids and row["selectable"]}
            if models:
                catalogs[provider] = models
            else:
                reasons.append(f"{labels.get(provider, provider)} · No eligible models")
        except ValueError as error:
            reasons.append(str(error))
    for role, selected in targets.items():
        if role == "core":
            continue
        current_provider = selected["provider"]
        current_model = selected["model"]
        details = catalogs.get(current_provider, {}).get(current_model, {})
        if "service_tier" in selected:
            for name, tier in details.get("service_tiers", {}).items():
                token = digest(canonical(["service_tier", role, current_provider, current_model, tier]))
                if apply and args["value"] == token:
                    receipt = client.send("set_service_tier", role=role, provider=current_provider,
                                          model=current_model, tier=tier)
                    if (receipt.get("role"), receipt.get("model"), receipt.get("service_tier")) != (
                        role, current_model, tier
                    ):
                        raise ValueError("desktop_setting_unconfirmed")
                    return {"status": "Service tier updated"}
                tiers.append({"role": role, "title": name.title(), "value": token,
                              "active": subscriptions.tier_label(selected["service_tier"], details) == name})
        for provider, models in catalogs.items():
            if role == "side":
                key = next((k for k, v in subscriptions.BINDINGS.items() if v == provider), None)
                if key:
                    token = digest(canonical(["provider", role, provider]))
                    if apply and args["value"] == token:
                        status = subscriptions.assign(client, f"set {key} side", owner["profile"],
                                                      owner["profile_revision"])
                        return {"status": status}
                    providers.append({"role": role, "title": labels[provider], "value": token,
                                      "active": provider == current_provider})
                if current_provider != provider:
                    continue
            for model, details in models.items():
                for effort in details.get("efforts") or [None]:
                    token = digest(canonical([role, provider, model, effort]))
                    if apply and args["value"] == token:
                        receipt = client.send("set_model", role=role, provider=provider,
                                              model=model, effort=effort, bind_provider=role != "side")
                        if receipt.get("model") != model or receipt.get("role") != role:
                            raise ValueError("desktop_setting_unconfirmed")
                        return {"status": "Model updated"}
                    active = (selected["provider"] == provider and selected["model"] == model
                              and (selected.get("effort") or details.get("default")) == effort)
                    choices.append({"role": role, "model": details.get("label", model),
                                    "provider": labels.get(provider, provider),
                                    "effort": (effort or "standard").title(), "value": token,
                                    "active": active})
    if apply:
        raise ValueError("model_unavailable")
    return {"revision": revision, "agents": choices, "tiers": tiers, "providers": providers,
            "roles": [role for role in targets if role != "core"], "unavailable": reasons}


def _desktop_picker(local, owner, target, action, args):
    """Use the terminal's owner-only Core pickers. Keep side bindings independent."""
    from .. import model_picker, permission_mode, slash, subscriptions
    from . import picker_bridge
    from .storage import canonical, digest

    client = local.client
    picker_bridge.validate_picker_args(action, args)
    field = args["field"]
    apply = action == "desktop-setting"
    revision = digest(canonical([client.run, args["epoch"], owner["profile_revision"], target]))
    value = args.get("value")
    if apply and revision != args["revision"]:
        raise ValueError("desktop_settings_changed")
    if apply and field in ("permissions", "provider") and not isinstance(value, str):
        raise ValueError("desktop_settings_changed")
    if field == "permissions":
        modes = permission_mode.available(client.edition)
        if not apply:
            return {"revision": revision, "current": permission_mode.current(owner["profile"]).value,
                    "permissions": {mode.value: mode.label for mode in modes}}
        if value not in {mode.value for mode in modes}:
            raise ValueError("permission_mode_unavailable")
        status = slash.permissions(client, owner["profile"], owner["profile_revision"], value)
        return {"status": status}
    if not target or target.get("role") != "core" or not target.get("model"):
        raise ValueError("desktop_model_unavailable")
    provider = next((key for key, name in subscriptions.BINDINGS.items() if name == target.get("provider")), None)
    if field == "provider":
        if not apply or not provider or value not in subscriptions.BINDINGS:
            raise ValueError("provider_unavailable")
        if value == "codex" and subscriptions.codex().state != "Connected":
            raise ValueError("chatgpt_sign_in_required")
        status = subscriptions.assign(client, f"set {value} {subscriptions.core_scope(owner['profile'], value)}", owner["profile"], owner["profile_revision"])
        return {"status": status}
    if field == "speed":
        picker = model_picker.ServiceTierPicker(client, _picker_result, "", local.workspace)
    else:
        picker = model_picker.ModelPicker(client, _picker_result, "core", local.workspace)
    if picker.target != target:
        raise ValueError("desktop_settings_changed")
    picker.refresh()
    if field == "speed":
        if not apply:
            return {"revision": revision, "current": picker.current, "choices": list(picker.tiers)}
        speed_val = value if "value" in args else args.get("service_tier")
        if not isinstance(speed_val, str):
            raise ValueError("desktop_settings_changed")
        if speed_val not in picker.tiers:
            raise ValueError("speed_unavailable")
        picker.requested = speed_val
        receipt = picker.select()
        if not receipt:
            raise ValueError("desktop_setting_unconfirmed")
        return {"status": receipt["outcome"]}
    if not apply:
        connected = bool(provider and subscriptions.codex().state == "Connected")
        return picker_bridge.build_picker_snapshot(
            local, owner, target, revision, picker.details, picker.models,
            provider_key=provider,
            chatgpt_connected=connected,
            role=args.get("role", "core"),
            others=picker_bridge.other_providers(client, target, chatgpt_connected=connected, synth_connected=subscriptions.synth_signed_in()),
        )
    return picker_bridge.apply_picker_mutation(local, owner, target, picker, args)


def _desktop_roster_events(local, epoch, owner, events):
    """Keep compact node lifecycle facts across the transcript's moving boundary."""
    from collections import deque

    from ..agent_state import lifecycle_fields
    from ..side_panel import profile_side_agents

    if not events:
        return events
    key = (local.client.run, epoch)
    first, last = events[0]["seq"], events[-1]["seq"]
    previous, cursor, facts = getattr(local, "desktop_roster", (None, 0, ()))
    if previous != key or cursor < first - 1 or cursor > last:
        cursor, facts = 0, ()
    roles = {node["id"] for node in owner["nodes"] if node["class"] == "subagent"}
    profile = owner.get("profile") or {}
    sides = set(profile_side_agents(profile))
    if profile.get("side"):
        sides.update(("side", "advisor"))
    kept = deque(maxlen=512)
    capacity_key, capacity = getattr(local, "desktop_delegation_facts", (None, {}))
    capacity = (
        {scope: event for scope, event in capacity.items() if event["seq"] <= last} if capacity_key == key else {}
    )

    def retain(event):
        kind, data = event["kind"], event["payload"]
        if kind == "delegation.refused":
            scope = data.get("scope")
            if (
                data.get("parent") == "core" and scope in ("per_run", "concurrent", "turns", "batch")
                and event["seq"] > capacity.get(scope, {}).get("seq", 0)
            ):
                capacity[scope] = event
            return
        if kind in {"node.opened", "node.status", "node.closed"} and data["node"] in roles:
            fields = ("node", "class", "parent", "display_name", "goal", "status", "status_label", "summary", "tool_id")
            payload = {field: data[field] for field in fields if field in data}
        elif kind == "turn.reserved" and data.get("role") in roles | sides:
            fields = ("id", "role", "model", "effort", "service_tier", "harness")
            payload = {field: data[field] for field in fields if field in data}
            cause = ((data.get("trigger") or {}).get("cause") or {}).get("kind")
            if cause in {"input", "system"}:
                payload["trigger"] = {"cause": {"kind": cause}}
        else:
            payload = lifecycle_fields(kind, data, sides)
            if payload is None:
                return
        kept.append({"kind": kind, "seq": event["seq"], "at": event.get("at"),
                     "turn": event.get("turn"), "payload": payload})

    if capacity_key != key and first > 1:
        from .panels import retained_core_delegation

        for event in retained_core_delegation(local.client, first):
            retain(event)

    # A cold reconnect has no in-process projection. Bound extra reads to eight pages.
    if not cursor and first > 1 and (roles or sides):
        after = max(0, first - 401)
        if after and sides:
            # Initial wake subscriptions often predate the transcript.
            for event in local.client.page(0):
                if event["seq"] <= after and event["kind"] == "agent_wakes.armed":
                    retain(event)
        for _ in range(8):
            page = local.client.page(after)
            if not page or page[0]["seq"] != after + 1:
                break
            for event in page:
                if event["seq"] < first:
                    retain(event)
            after = page[-1]["seq"]
            if after >= first - 1:
                break
    else:
        kept.extend(facts)
    for event in events:
        if event["seq"] > cursor:
            retain(event)
    local.desktop_roster = (key, last, kept)
    local.desktop_delegation_facts = (key, capacity)
    prefix = sorted(
        [event for event in (*kept, *capacity.values()) if event["seq"] < first],
        key=lambda event: event["seq"],
    )
    return prefix + events


def _last_replies(agents, items):
    """An idle side agent whose turn left no result shows what it last answered in its own thread."""
    said = {row["recipient"]: row["text"] for row in items if row["role"] == "agent"}
    for agent in agents:
        if agent["group"] == "side" and agent["status"] == "Watching" and agent["result"] in {"", "quiet check"}:
            agent["result"] = said.get(agent["id"], "")[:1200]


def _desktop_opening(local, epoch, events, recipients=SHIPPED_RECIPIENTS):
    """Keep the thread identity independent of the sliding chat and tool history."""
    from ..history_wire import shown_input

    if not events:
        return None
    first = events[0]["seq"]
    key = (local.client.run, epoch)
    cached = getattr(local, "desktop_opening", None)
    if cached and cached[0] == key and cached[1]["seq"] <= events[-1]["seq"]:
        return cached[1]

    # On reconnect, look up the original owner prompt once. A later side message
    # must never become the title just because it is first in the visible window.
    after = 0
    for _ in range(4):
        page = events if after + 1 == first else local.client.page(after)
        if not page or page[0]["seq"] != after + 1:
            break
        for event in page:
            if event["seq"] > events[-1]["seq"]:
                return None
            data = event["payload"]
            if (event["kind"] == "input.received" and data.get("from") == "owner"
                    and data.get("target") in recipients):
                projected = (event.get("history_change") or {}).get("upsert") or data
                opening = {"seq": event["seq"], "recipient": data["target"],
                           "text": shown_input({**data, **projected})[:256]}
                local.desktop_opening = (key, opening)
                return opening
        after = page[-1]["seq"]
        if after >= events[-1]["seq"]:
            break
    return None


def _name_reply_models(items, turn_models, current):
    """Name a Core reply's model only when its turn ran on a model other than the thread's current one."""
    for item in items:
        model = turn_models.get(item.get("turn"))
        if item["role"] == "agent" and item["recipient"] == "core" and model and model != current:
            item["model"] = model


def _desktop_handoffs(event, recipients=SHIPPED_RECIPIENTS):
    """Keep inter-agent messages in the affected side sessions, outside Core chat."""
    from ..advice_words import advice_text, stale_mark
    from ..side_panel import handoff_lines

    for endpoint, text in handoff_lines(event["payload"]):
        recipient = _desktop_role(endpoint)
        if recipient in recipients - {"core"}:
            yield {"seq": event["seq"], "turn": event.get("turn"), "recipient": recipient,
                   "role": "handoff", "text": text}
    # A side agent's request to Core is the visible cause of the Core turn it may start.
    data = event["payload"] if isinstance(event["payload"], dict) else {}
    sender, summary = _desktop_role(data.get("from")), data.get("summary")
    if (data.get("to") in {"core", "agent"} and sender in recipients - {"core"}
            and isinstance(summary, str) and summary.strip()):
        said = advice_text(data)
        yield {"seq": event["seq"], "turn": event.get("turn"), "recipient": "core",
               "role": sender, "to": "core", "label": f"{agent_name(sender)} → Core{stale_mark(data)}",
               "text": said[:8000] + ("…" if len(said) > 8000 else "")}


def _desktop_message(client, event, recipient, recipients=SHIPPED_RECIPIENTS):
    from ..history_wire import message_text, shown_input

    data = event["payload"]
    projected = (event.get("history_change") or {}).get("upsert") or data
    if event["kind"] == "input.received" and data.get("from") == "owner":
        recipient = data["target"]
        role = "user"
    elif event["kind"] == "message.completed":
        role = "agent"
    else:
        return None
    recipient = _desktop_role(recipient)
    if recipient not in recipients:
        return None
    text = (shown_input({**data, **projected}) if role == "user"
            else without_handoff_markers(message_text(client, projected)))
    return {"seq": event["seq"], "turn": event.get("turn"), "recipient": recipient,
            "role": role, "text": text[:8000] + ("…" if len(text) > 8000 else "")}


def _desktop_earlier_messages(local, epoch, cursor, before, recipients=SHIPPED_RECIPIENTS):
    """Backfill only visible chat from bounded TUI history. Never replay old controls."""
    local.desktop_earlier_inputs = ()
    if before <= 1:
        return []
    key = (local.client.run, epoch, cursor, before)
    cached = getattr(local, "desktop_messages", None)
    if cached and cached[0] == key:
        local.desktop_earlier_inputs = cached[2]
        return cached[1]
    from ..client import previous_display_page

    rows = []
    for _ in range(8):
        history, state = local.client.history_page(at=cursor, before=before)
        previous = previous_display_page(history, state)
        if history["cursor"] != cursor or (previous is not None and previous >= before):
            raise ValueError("desktop_history_changed")
        rows[:0] = history["rows"]
        if previous is None:
            break
        before = previous
    hidden = _desktop_requeued(rows)
    messages = []
    for event in rows:
        if event["kind"] == "agent.message":
            messages.extend(_desktop_handoffs(event, recipients))
            continue
        if event["kind"] in NOTICE_KINDS:
            messages.extend(notice_items(event))
            continue
        if event["kind"] not in {"input.received", "message.completed"} or event["seq"] in hidden:
            continue
        recipient = event["payload"].get("role") or event["actor"]
        message = _desktop_message(local.client, event, recipient, recipients)
        if message:
            messages.append(message)
    local.desktop_earlier_inputs = tuple(event for event in rows if event["kind"].startswith("input."))
    local.desktop_messages = (key, messages, local.desktop_earlier_inputs)
    return messages


def _unanswered(local) -> UnansweredJournal:
    """Core's unanswered question, read once per connection and then only as the journal grows."""
    client = local.client
    held = getattr(local, "unanswered", None)
    if held is None or held[0] is not client:
        held = local.unanswered = (client, UnansweredJournal(client))
    return held[1]


def _desktop_manager_target(client, owner, targets, epoch):
    """Single resolved Manager target for both the Pill and Desktop views."""
    from .. import subscriptions
    from .storage import canonical, digest

    manager = targets.get("manager") or targets.get("side") or {}
    has_agent = any(row["id"] == "manager" and row["group"] == "side"
                    for row in _desktop_agents(client, owner, []))
    provider = manager.get("provider")
    model = manager.get("model")
    effort = manager.get("effort")
    service_tier = manager.get("service_tier")
    tier = subscriptions.tier_label(service_tier, {"tier": "standard"}) if model else None
    revision = digest(canonical([
        client.run, epoch, owner.get("profile_revision"),
        {"provider": provider, "model": model, "effort": effort,
         "service_tier": service_tier, "enabled": has_agent},
    ]))
    if not has_agent:
        available, reason = False, "manager_unavailable"
    elif not provider or not model:
        available, reason = False, "manager_provider_unavailable"
    elif not _verified_target(manager):
        available, reason = False, "manager_model_unverified"
    elif provider == "chatgpt-subscription" and subscriptions.codex().state != "Connected":
        available, reason = False, "chatgpt_sign_in_required"
    else:
        available, reason = True, None
    return {
        "available": available,
        "reason": reason,
        "provider": provider,
        "model": model,
        "effort": (effort or "default") if model else None,
        "tier": tier,
        "revision": revision,
    }


MANAGER_INPUT_BYTES_MAX = 4096
# What one bridge request holds, with room for its escapes; the app's ``ComposerField.maxDraftBytes``.
DESKTOP_MESSAGE_BYTES_MAX = 40_960


def _submit_native_manager(client, owner, targets, manager_target, args, *, direct=False):
    """Submit through the resolved native Manager owner surface."""
    from .. import subscriptions
    from ..manager_drafts import mark_sending
    from ..session import validate_message
    from .screen_panel import ScreenPanels, submit

    revision = args.get("target_revision")
    optional = {"target_revision"} if direct else {"target_revision", "panels"}
    if (direct or "target_revision" in args) and (not isinstance(revision, str) or not revision):
        raise ValueError("invalid_desktop_message")
    text, operation = args["text"], args["operation"]
    if (
        args.keys() - optional != {"text", "epoch", "operation"}
        or not isinstance(text, str) or not isinstance(operation, str) or len(operation) != 32
        or any(c not in "0123456789abcdef" for c in operation)
        or "\0" in text or len(text.encode()) > MANAGER_INPUT_BYTES_MAX
    ):
        raise ValueError("invalid_desktop_message")
    validate_message(text)
    panels = ScreenPanels.decode(args["panels"]) if "panels" in args else None
    if revision is not None and revision != manager_target["revision"]:
        raise ValueError("manager_target_changed")
    if not manager_target["available"]:
        raise ValueError(manager_target["reason"] or "manager_unavailable")
    target, routed_text = _desktop_assignment(text)
    if direct and (target != "manager" or routed_text != text):
        raise ValueError("manager_explicit_routing")
    validate_message(routed_text)
    selected = targets.get(target) or (targets.get("side") if target == "manager" else None) or {}
    if not _verified_target(selected):
        raise ValueError("manager_model_unverified")
    if selected.get("provider") == "chatgpt-subscription" and subscriptions.codex().state != "Connected":
        raise ValueError("chatgpt_sign_in_required")
    if target in {"side", "visualizer"} and not any(
        row["id"] == target and row["group"] == "side" for row in _desktop_agents(client, owner, [])
    ):
        raise ValueError("side_agent_unavailable")
    mark_sending(client.state, client.run, text=text, operation=operation)
    receipt = submit(client, operation=operation, target=target, text=routed_text, panels=panels)
    if receipt["id"] != operation or receipt["target"] != target:
        raise ValueError("delivery_unconfirmed")
    return {
        "seq": receipt["seq"], "operation": operation, "recipient": target,
        "target_revision": manager_target["revision"],
        "provider": selected.get("provider"), "model": selected.get("model"),
    }


def _terminal_manager_context(local):
    """Resolve the same native owner target without changing the desktop run allowlist."""
    from . import pairing
    from .state import Session

    client = local.client
    if client.viewer is not None:
        raise ValueError("owner_required")
    owner = pairing.attach(local)
    head, _ = Session(local).snapshot()
    if client.companion("status").get("status") != "unbound" or not owner.get("profile"):
        raise ValueError("desktop_session_changed")
    model_view = client.send("snapshot")
    if model_view.get("run") != client.run:
        raise ValueError("desktop_session_changed")
    targets = {entry["role"]: entry for entry in model_view["model_targets"]}
    return owner, head.epoch, targets, _desktop_manager_target(client, owner, targets, head.epoch)


def terminal_manager_target(local):
    _, epoch, _, target = _terminal_manager_context(local)
    return epoch, target


def send_terminal_manager(local, arguments):
    owner, epoch, targets, target = _terminal_manager_context(local)
    if epoch != arguments.get("epoch"):
        raise ValueError("desktop_session_changed")
    return _submit_native_manager(local.client, owner, targets, target, arguments, direct=True)


def _core_last_usage(owner):
    """The last turn's own count: none for an answer that was cut off, and never the count of the one before it."""
    usage = owner.get("context_usage") or {}
    report = {} if usage.get("unreported") else usage.get("last_report") or {}
    return {key: report[key] for key in ("input_tokens", "output_tokens") if key in report}


def _manager_last_usage(events):
    """Token totals belong to a role. They are never a provider charge."""
    for event in reversed(events):
        data = event["payload"]
        if event["kind"] != "turn.finished" or data.get("role") != "manager":
            continue
        usage = data.get("usage")
        keys = ("input_tokens", "output_tokens")
        if isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0 for k in keys):
            return {k: usage[k] for k in keys}
        break
    return {}


def _desktop_thread(local, action, args):
    """Native coding view. The inherited app pipe only accepts a local owner run."""
    from ..client import Rejected
    from ..core_eligibility import runtime_core_refusal
    from ..session import validate_message
    from . import pairing
    from .state import Session

    client = local.client
    if client.viewer is not None or not client.run.startswith("code-"):
        raise ValueError("desktop_owner_required")
    owner = pairing.attach(local)
    session = Session(local)
    head, _ = session.snapshot()
    if (head.epoch != args.get("epoch") or client.companion("status").get("status") != "unbound"
            or not owner.get("profile")):
        raise ValueError("desktop_session_changed")
    if action == "desktop-draft":
        from ..manager_drafts import add_spoken, exchange, take_accepted

        if set(args) == {"epoch", "capture", "text"}:
            take_accepted(client)
            return add_spoken(client.state, client.run, capture=args["capture"], text=args["text"])
        if set(args) not in ({"epoch"}, {"epoch", "revision", "text"}):
            raise ValueError("invalid_arguments")
        if "text" not in args:
            take_accepted(client)
        return exchange(client.state, client.run, revision=args.get("revision", ""), text=args.get("text"))
    if action == "desktop-playbook":
        return _desktop_playbook(client, owner, args)
    if action == "desktop-memory":
        from .desktop_memory import desktop_memory

        return desktop_memory(client, args)
    if action == "desktop-options" and args.get("field") == "model":
        from ..model_refresh import refresh as refresh_models
        refresh_models(client, owner["profile"]["core"])
    model_view = client.send("snapshot", **({"at": owner["cursor"]} if action in {"desktop-thread", "desktop-steer"} else {}))
    bound_history = _desktop_bound_history(model_view, client.run, owner["cursor"])
    reservations = (
        bound_history["active_turns"]
        if bound_history is not None and isinstance(bound_history.get("active_turns"), list)
        else None
    )
    targets = {entry["role"]: entry for entry in model_view["model_targets"]}
    manager_target = _desktop_manager_target(client, owner, targets, head.epoch)
    enabled = manager_target["available"]
    if action in {"desktop-options", "desktop-setting"}:
        if args.get("field") == "agents":
            return _agent_options(local, owner, targets, action, args)
        return _desktop_picker(local, owner, targets.get("core"), action, args)
    if action == "desktop-decision":
        from ..structured_approvals import ApprovalCoordinator

        if not hasattr(local, "approval_coordinator"):
            local.approval_coordinator = ApprovalCoordinator()
        return _desktop_approval(client, owner, args, coordinator=local.approval_coordinator,
                                 closed=_closed_approvals(local), superseded=_superseded_approvals(local),
                                 revoked=_revoked_approvals(local), installs=getattr(local, "pack_installs", None))
    if action == "desktop-manager":
        return _submit_native_manager(client, owner, targets, manager_target, args)
    if action in {"desktop-send", "desktop-agent-send", "desktop-steer"}:
        target = args["role"] if action == "desktop-agent-send" else "core"
        if action == "desktop-agent-send":
            args = {k: v for k, v in args.items() if k != "role"}
        turn = args.get("turn")
        if action == "desktop-steer" or (action == "desktop-agent-send" and "turn" in args):
            if not isinstance(turn, str) or not turn:
                raise ValueError("invalid_turn")
            args = {k: v for k, v in args.items() if k != "turn"}
        text, operation = args["text"], args["operation"]
        if (set(args) != {"text", "epoch", "operation"} or not isinstance(text, str)
                or not isinstance(operation, str) or len(operation) != 32
                or any(c not in "0123456789abcdef" for c in operation)
                or "\0" in text or len(text.encode()) > DESKTOP_MESSAGE_BYTES_MAX):
            raise ValueError("invalid_desktop_message")
        if turn is not None:  # A step boundary takes one short text.
            validate_message(text)
        if action == "desktop-agent-send" and turn is not None:
            return message_subagent(client, owner, target, turn, text, operation)
        if action == "desktop-agent-send" and not any(
            row["id"] == target and row["group"] == "side" for row in _desktop_agents(client, owner, [])
        ):
            raise ValueError("side_agent_unavailable")
        if action == "desktop-steer":
            return _desktop_control(client, owner, turn, text, operation, reservations=reservations)
        parts = long_message_parts(text, partial(upload_blob, client))
        if target == "core":
            from ..live_turns import submit_core_turn
            try:
                receipt = submit_core_turn(client, text, operation, parts=parts)
            except Rejected as error:
                if (refusal := runtime_core_refusal(error.refusal)) is not None:
                    raise ValueError(refusal[0]) from error
                raise
        else:
            receipt = client.send("submit_input", id=operation, target=target, parts=parts)
        if receipt["id"] != operation or receipt["target"] != target:
            raise ValueError("delivery_unconfirmed")
        return {"seq": receipt["seq"], "operation": operation, "recipient": target}

    if action == "desktop-agent-stop" and set(args) == {"epoch", "role", "turn"}:
        _stop_agent(client, owner, args["role"], args["turn"])
        return {"status": ""}
    if action in RECOVERY_ACTIONS:
        side = {row["id"] for row in _desktop_agents(client, owner, []) if row["group"] == "side"}
        return recover(client, owner, side, _unanswered(local), action, args)
    if action == "desktop-job-stop" and set(args) == {"epoch", "job", "operation"}:
        from .desktop_jobs import stop_desktop_local_job

        return stop_desktop_local_job(client, local.workspace, args["job"], args["operation"])
    if action == "desktop-cancel" and set(args) == {"epoch", "turn"}:
        _desktop_control(client, owner, args["turn"])
        return {"status": "Stopping…"}
    if action != "desktop-thread" or set(args) != {"epoch"}:
        raise ValueError("invalid_desktop_action")
    cursor = owner["cursor"]
    after = max(0, cursor - 180)
    recipients = thread_recipients(owner)
    items = list(_desktop_earlier_messages(local, head.epoch, cursor, after + 1, recipients))
    from ..approvals import DeniedFilePreviews, decision
    from ..job_tray import TERMINAL, job_notice
    from ..owner_activity import OwnerActivityProjection
    from ..plugin_read_status import PluginReadStatus
    from .desktop_effects import EffectLabels, decision_row

    installs = getattr(local, "pack_installs", None)
    plugin_reads = PluginReadStatus()
    effect_labels = EffectLabels()
    denied_file_previews = DeniedFilePreviews()
    owner_activity = OwnerActivityProjection()
    activity_items = {}
    tool_items, tool_targets = {}, {}
    events, turns, effect_targets, turn_models = [], {}, {}, {}
    for _ in range(12):
        if after >= cursor:
            break
        page = client.page(after)
        if not page or page[0]["seq"] > cursor:
            raise ValueError("desktop_history_changed")
        for event in page:
            if event["seq"] > cursor:
                break
            if event["seq"] <= after:
                raise ValueError("event_cursor_stalled")
            after = event["seq"]
            events.append(event)
            kind, data = event["kind"], event["payload"]
            if kind == "turn.reserved":
                turns[event.get("turn") or data.get("id")] = data.get("role")
                if isinstance(data.get("model"), str) and data["model"]:
                    turn_models[event.get("turn") or data.get("id")] = data["model"]
            recipient = _desktop_role(data.get("role") or turns.get(event.get("turn")) or event["actor"])
            if kind == "agent.message":
                items.extend(_desktop_handoffs(event, recipients))
                continue
            if kind in NOTICE_KINDS:
                items.extend(notice_items(event))
                continue
            if kind in {"input.received", "message.completed"}:
                message = _desktop_message(client, event, recipient, recipients)
                if message:
                    items.append(message)
                continue
            plugin_read = plugin_reads.observe(event)
            effect_labels.observe(event)
            denied_preview = denied_file_previews.observe(event)
            source_job = job_notice(event) if kind == "source.fact" else None
            activity = owner_activity.observe(event, source_job if source_job and source_job.state in TERMINAL else None)
            item_detail = None
            verdict = decision(event, effect_targets)
            if activity is not None:
                role, text, item_detail = "activity", f"{activity.header} · {activity.text}", activity.detail
                recipient = "core"
                prior = activity_items.pop(activity.replace_sequence, None)
                if prior is not None and kind == "source.fact":
                    prior.update(text=text[:8000] + ("…" if len(text) > 8000 else ""), detail=item_detail)
                    activity_items[activity.sequence] = prior
                    continue
                if prior is not None:
                    items.remove(prior)
            elif plugin_read:
                role = "activity"
                item_detail = plugin_read.detail
                text = " · ".join(filter(None, ("Extension read", plugin_read.subject, plugin_read.reason)))
                if recipient not in recipients:
                    recipient = "core"
            elif verdict and not verdict.auto_approved and kind not in {"approval.requested", "approval.closed"}:
                if recipient not in recipients:
                    recipient = "core"
                role = "activity"
                text, item_detail = decision_row(kind, data, verdict, effect_labels,
                                                 plugin_reads.context(verdict.effect))
                if installs is not None and kind == "effect.approved" and (state := installs.words(verdict.effect)):
                    text = f"{text} · {state}"
                if denied_preview is not None:
                    text = f"{text.split(' · ', 1)[0]} · {denied_preview.summary(verdict, verdict.path)}"
                    item_detail = denied_preview.inspection(verdict, event)
            elif kind == "side.outcome" and _direct_quiet(events, data):
                role, text = "activity", "No reply"
            elif kind == "tool.started":
                role, text = "activity", str(data["kind"]).replace("_", " ").capitalize()
                tool_targets[(event.get("turn"), data.get("tool_id"))] = data.get("target")
            elif kind == "tool.finished" and isinstance(data.get("replaced_by"), str) and data["replaced_by"]:
                # A newer proposal replaced this call's proposal: nobody denied it (runtime c66d76bd1).
                key = (event.get("turn"), data.get("tool_id"))
                text = _replaced_tool_row(tool_targets.get(key), data.get("path"))
                if (started := tool_items.get(key)) is not None:
                    started["text"] = text
                    continue
                role = "activity"
            elif kind == "effect.approval.refused" and (
                    text := _approval_refused_row(data, effect_labels)) is not None:
                role = "activity"
            elif kind == "effect.invalidated" and data.get("reason") == "grant_revoked" and isinstance(
                    data.get("effect"), str):
                role = "activity"
                text = _revoked_read_row(data, plugin_reads.context(data["effect"]))
            elif kind in {"turn.finished", "approval.requested", "input.not_delivered", "input.withdrawn",
                          "input.quarantined", "file.changed", "turn.reserved"}:
                ended = data.get("outcome", {})
                outcome = ended.get("kind") if isinstance(ended, dict) else ended
                revoked = ended.get("plugin") if isinstance(ended, dict) else None  # SUB-591: only with `plugin_revoked`
                if kind == "turn.finished" and outcome in {"completed", "success"}:
                    continue
                role = "activity"
                text = {"approval.requested": "Approval requested",
                        "turn.reserved": "Working", "file.changed": "Edited a file",
                        "input.not_delivered": "Message not delivered", "input.withdrawn": "Message withdrawn",
                        "input.quarantined": "Message delivery not confirmed",
                        "turn.finished": _desktop_turn_status(outcome, data.get("fault"), revoked)}[kind]
            else:
                continue
            if recipient not in recipients:
                continue
            item = {"seq": event["seq"], "turn": event.get("turn"), "recipient": recipient,
                    "role": role, "text": text[:8000] + ("…" if len(text) > 8000 else "")}
            if item_detail:
                item["detail"] = item_detail
            if activity is not None:
                activity_items[activity.sequence] = item
            if kind == "tool.started":
                tool_items[(event.get("turn"), data.get("tool_id"))] = item
            items.append(item)
    opening = _desktop_opening(local, head.epoch, events, recipients)
    roster_events = _desktop_roster_events(local, head.epoch, owner, events)
    if after != cursor or session.snapshot()[0].epoch != head.epoch:
        raise ValueError("desktop_history_changed")
    active = _desktop_active(reservations if reservations is not None else events, recipients)
    owner_steering, steering = _desktop_steering(
        events, active, reservations, model_view.get("steering") if bound_history is not None else None,
    )
    hidden = _desktop_requeued(events)
    items = [row for row in items if row["seq"] not in hidden]
    queue = OwnerQueue((*getattr(local, "desktop_earlier_inputs", ()), *events))
    mark_paused(items, {event["turn"]: event["seq"] for event in events
                        if event["kind"] == "turn.finished" and event.get("turn")}, queue.put_back)
    queued = {_desktop_role(role): count for role, count in queue.counts().items()}
    # A message that no pause holds starts at once, or after the turn that runs.
    waiting = ({role: count for role, count in queued.items() if role in recipients}
               if owner.get("provider_pauses") else {})
    held = {role for target in queue.holding() if (role := _desktop_role(target)) in recipients}
    items = [row for row in items if not (row["role"] == "activity" and row["text"] == "Working"
                                         and row["turn"] not in active)]
    live = _desktop_live(local, cursor, active)
    streaming = {row["recipient"] for row in live}
    items = [row for row in items if not (row["role"] == "activity" and row["text"] == "Working"
                                         and row["recipient"] in streaming)]
    items.extend(live)
    items.extend(waiting_rows(waiting, set(active.values())))
    _name_reply_models(items, turn_models, targets.get("core", {}).get("model", ""))
    add_briefs((row for row in items if row["role"] == "agent"), "text")
    bounded, size = [], 0
    for item in reversed(items):
        size += len(item["text"].encode()) + len(item.get("detail", "").encode())
        if size > 120000:
            break
        bounded.append(item)
    from ..account_usage import last_turn_price
    from .automation_rpc import automation_thread_payload
    from .desktop_jobs import desktop_local_jobs, desktop_pack_runs
    from .picker_bridge import desktop_thread_picker_payload

    delegation = {}
    progress = agent_progress(local, head.epoch, owner, events, reservations or ())
    agents = _desktop_agents(client, owner, roster_events, targets, delegation, progress) + _desktop_swarms(events)
    _last_replies(agents, items)
    add_briefs(agents, "result")
    local_jobs = desktop_local_jobs(client, local.workspace) + desktop_pack_runs(client, events)
    unanswered = _unanswered(local).current(cursor, events)
    return {"cursor": cursor, "opening": opening, "model_settings": _desktop_model_settings(targets),
            "core_provider": targets.get("core", {}).get("provider") or owner["profile"].get("core"),
            "manager_last_usage": _manager_last_usage(events),
            "last_price": last_turn_price(events, "core"),
            "manager_last_price": last_turn_price(events, "manager"),
            "last_usage": _core_last_usage(owner),
            "side_models": {role: target.get("model", "") for role, target in targets.items()},
            "agents": agents, "agents_reading": totals_partial(local), "local_jobs": local_jobs, **delegation,
            **automation_thread_payload(local),
            **desktop_thread_picker_payload(local, owner, targets, head.epoch),
            "items": bounded[::-1], "model": targets.get("core", {}).get("model", ""),
            "active": active, "active_since": _desktop_active_since(reservations if reservations is not None else events, active),
            "owner_steering": owner_steering, "steering": steering,
            "queued": queued.get("core", 0), "waiting": waiting,
            "unanswered": None if unanswered is None else unanswered.question,
            "resume": resumable(held, targets, owner.get("provider_pauses") or ()), "approval": _desktop_approval(
                client, owner, None, None, _closed_approvals(local), _superseded_approvals(local, events),
                _revoked_approvals(local, events)),
            "manager_enabled": enabled, "manager_target": manager_target,
            "permissions": owner["profile"].get("permissions", "manual")}


def _dispatch_app_action(local, action, arguments):
    from ..plugins_ui.rpc import PLUGINS_RPC_ACTIONS, dispatch_plugins_rpc
    from .automation_rpc import (
        AUTOMATION_RPC_ACTIONS,
        STREAM_RPC_ACTIONS,
        dispatch_automation_rpc,
        dispatch_stream_rpc,
    )
    from .portals_bridge import PORTALS_RPC_ACTIONS, dispatch_portals_rpc

    if action == "auth-session":
        from ..auth_session.pipe import dispatch_companion_auth_session

        return dispatch_companion_auth_session(local, arguments)
    if action in PLUGINS_RPC_ACTIONS:
        return dispatch_plugins_rpc(local, action, arguments)
    if action in _TEMPER_DAG:
        from .temper_dag_owner import dispatch_dag_owner_rpc

        return dispatch_dag_owner_rpc(local, action, arguments)
    if action in AUTOMATION_RPC_ACTIONS:
        return dispatch_automation_rpc(local, arguments)
    if action in STREAM_RPC_ACTIONS:
        return dispatch_stream_rpc(local, action, arguments)
    if action in PORTALS_RPC_ACTIONS:
        return dispatch_portals_rpc(local, action, arguments)
    if action in _NOTEBOOK:
        from .notebook_bridge import dispatch_notebook_rpc

        return dispatch_notebook_rpc(local, action, arguments)
    if action in _RESEARCH_LITE:
        from ..research_lite import dispatch_companion_rpc

        return dispatch_companion_rpc(local, action, arguments)
    from .owner import execute
    if action == "desktop-resume":
        # Explicit local owner action only. Snapshot polling and attachment stay passive.
        if arguments:
            raise ValueError("invalid_arguments")
        _reopen_saved_thread(local, project=True)
        result = {"resumed": True}
    elif action in _DESKTOP:
        result = _desktop_thread(local, action, arguments)
    else:
        result = execute(local, action, arguments)
    if action == "snapshot" and arguments.get("surface") == "floating":
        _floating_panels(local.client, result)
    return result


def _handle_legacy_line(local, raw, writer):
    from .bridge import refusal
    from .storage import canonical, decode

    serial = None
    try:
        message = decode(raw)
        serial = message["id"]
        if type(serial) is not int or not 0 < serial < 2**53:
            serial = None
            raise ValueError("invalid_request_id")
        if (set(message) != {"id", "action", "arguments"} or message["action"] not in _APP_ACTIONS
                or not isinstance(message["arguments"], dict)):
            raise ValueError("app_request_refused")
        result = _dispatch_app_action(local, message["action"], message["arguments"])
        frame = canonical({"id": serial, "result": result})
        if len(frame) > 1048576:
            raise ValueError("app_response_limit")
    except (KeyError, ValueError, TypeError, OSError, EOFError, RuntimeError) as error:
        frame = canonical({"id": serial, "error": refusal(error)})
    writer.write(frame + b"\n")
    writer.flush()


def app(local, reader, writer):
    """Inherited owner pipe, with the installs that its approvals ask for."""
    from .pack_installs import ChildInstaller

    serve_app(local, reader, writer, ChildInstaller())


def serve_app(local, reader, writer, installer):
    """The pipe, with INSTALLER for the packs. No request waits for an install, and none outlives the pipe."""
    from .pack_installs import PackInstalls

    def read_again() -> None:
        if (server := getattr(local, "bridge_server", None)) is not None:
            server.trigger_resync("pack_install")

    local.pack_installs = PackInstalls(local.client, installer, read_again)
    try:
        _serve_app(local, reader, writer)
    finally:
        local.pack_installs.close()


def _serve_app(local, reader, writer):
    """Negotiates `push.v1` at startup or keeps legacy request/response."""
    from ..structured_approvals import ApprovalCoordinator
    from .bridge_stream import (
        BRIDGE_PROTOCOL_LEGACY,
        BRIDGE_PROTOCOL_PUSH_V1,
        BridgeProtocolError,
        PushBridgeServer,
        encode_error_frame,
        encode_result_frame,
        try_negotiate_handshake,
    )
    from .storage import canonical, decode

    if not hasattr(local, "approval_coordinator"):
        local.approval_coordinator = ApprovalCoordinator()

    first_raw = reader.readline(65537)
    if not first_raw or len(first_raw) > 65536 or not first_raw.endswith(b"\n"):
        return

    try:
        first_message = decode(first_raw)
        protocol, handshake = try_negotiate_handshake(first_message)
    except BridgeProtocolError as error:
        req_id = first_message.get("id") if isinstance(locals().get("first_message"), dict) else None
        if type(req_id) is not int or not 0 < req_id < 2**53:
            req_id = None
        writer.write(canonical(encode_error_frame(req_id, error.code, error.message)) + b"\n")
        writer.flush()
        return
    except (KeyError, ValueError, TypeError):
        # Malformed first frame falls through to legacy error formatting for compatibility.
        _handle_legacy_line(local, first_raw, writer)
        protocol, handshake = BRIDGE_PROTOCOL_LEGACY, None
    else:
        if protocol == BRIDGE_PROTOCOL_PUSH_V1 and handshake is not None:
            from ..automation_session import READ_ERRORS
            from ..plugins_ui.rpc import controller_for_local
            from .automation_rpc import controller_for_local as automations_for_local
            from .bridge_pump import DaemonPushPump, daemon_target_from_local

            automations = None if local.client.viewer is not None else automations_for_local(local)
            plugins_controller = controller_for_local(local)
            server: PushBridgeServer | None = None
            pump: DaemonPushPump | None = None

            def _on_subscribe(after: int) -> None:
                if server is None:
                    return
                if automations is not None:
                    try:
                        server.publish_automations_changed(
                            automations.snapshot_event().to_dict(), after=after, through=after)
                    except READ_ERRORS as error:
                        # The pump reads again on its own; the attach itself must not fail.
                        logging.getLogger(__name__).warning(
                            "automations not read at attach: error=%s: %s", type(error).__name__, error)
                if pump is not None:
                    pump.subscribe(after)

            server = PushBridgeServer(
                reader,
                writer,
                lambda method, params: _dispatch_app_action(local, method, params),
                allowed_methods=_APP_ACTIONS,
                on_subscribe=_on_subscribe,
                on_unsubscribe=lambda: pump.unsubscribe() if pump is not None else None,
                on_resync_ack=lambda cursor: pump.acknowledge_resync(cursor) if pump is not None else None,
            )
            pump = DaemonPushPump(
                server,
                target=daemon_target_from_local(local),
                automations=automations, plugins=plugins_controller,
            )
            local.bridge_server = server
            local.bridge_pump = pump
            plugins_controller.register_client(
                server.attachment,
                callback=lambda event: server.publish_plugins_changed(event.to_dict()),
            )
            if automations is not None:
                automations.register_client(
                    server.attachment,
                    callback=lambda event: server.publish_automations_changed(event.to_dict()),
                )
            local.approval_coordinator.subscribe(
                server.attachment,
                lambda event: server.publish_approval_settled(
                    event.to_dict(),
                    through=event.settled_at_seq,
                ),
            )
            local.pack_installs.resume()
            try:
                server.serve(initial_handshake=handshake)
            finally:
                pump.close()
                plugins_controller.unregister_client(server.attachment)
                if automations is not None:
                    automations.unregister_client(server.attachment)
                local.approval_coordinator.unsubscribe(server.attachment)
                if getattr(local, "bridge_server", None) is server:
                    local.bridge_server = None
                if getattr(local, "bridge_pump", None) is pump:
                    local.bridge_pump = None
            return
        if protocol == BRIDGE_PROTOCOL_LEGACY and handshake is not None:
            writer.write(canonical(encode_result_frame(handshake.id, {"bridge_protocol": BRIDGE_PROTOCOL_LEGACY})) + b"\n")
            writer.flush()
        else:
            _handle_legacy_line(local, first_raw, writer)

    while raw := reader.readline(65537):
        if len(raw) > 65536 or not raw.endswith(b"\n"):
            return
        _handle_legacy_line(local, raw, writer)
