"""Attach by default. New runs require an explicit owner-confirmed bind or Manager plan."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
from collections.abc import Mapping
from contextlib import nullcontext
from functools import partial

from .. import (
    agent_box,
    auto_approve_command,
    box_command,
    egress_sites_edit,
    leak_command,
    model_access,
    research_comparison,
    run_plan,
    security_command,
)
from ..agent_accounts import SYNTH, by_provider
from ..agent_labels import NODE_LABELS, agent_name
from ..agent_progress import without_handoff_markers
from ..core_accounts import SignInRequired, has_account, require_account, use_connected_account
from ..labels import capital, refusal_words
from ..live_thinking import read_live_activity, read_live_thinking
from ..model_ui.picker_types import format_provider_label
from ..paste_blob import long_message_parts, upload_blob
from ..runtime_refusal import RuntimeUnreachable
from ..session_command import session_command
from ..swarms_offered import SWARMS_OFFERED
from ..terminal_output import print_text
from ..turn_phase import stop_taken
from ..unanswered import UnansweredJournal
from . import CONTEXT_OPERATIONS, MEASUREMENT, MEASUREMENT_OPERATIONS, SOURCE_CONTEXT, desktop_branch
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
    side_turn_faults,
    thread_recipients,
    totals_partial,
)
from .desktop_queue import (
    compact_queued_effort,
    context_meter,
    core_turn,
    queue_action,
    queued_changes,
    running_model,
    split_queue,
)
from .desktop_recovery import RECOVERY_ACTIONS, recover
from .desktop_waiting import OwnerQueue, held_back, held_by, mark_paused, name_holds, resumable, waiting_rows
from .desktop_wakes import desktop_timers, wake_now, woke_words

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
                        help="Start the runtime of a recorded thread that a person opens")


def _reopen_saved_thread(local):
    """A person opens a recorded thread. This starts its runtime, never a new run.

    Work that the journal calls running may be left from a runtime that was killed, and only the next runtime can
    settle it. So the journal's word does not refuse: one runtime at a time holds the writer lock.
    """
    import sqlite3
    from contextlib import closing

    from .. import installer, session
    from . import pairing
    from .manager_sessions import MANAGER_PREFIX
    from .recorded_threads import CONVERSATION_RUN, PERSONS_RUNS, conversations_root

    client = local.client
    root = conversations_root()
    if client.viewer is not None or client.state != session.state_for(local.workspace):
        raise ValueError("invalid_saved_thread")
    private = local.workspace.is_relative_to(root)
    own_folder = local.workspace == root / client.run and CONVERSATION_RUN.fullmatch(client.run)
    if client.run.startswith(MANAGER_PREFIX) or (private and not own_folder):
        raise ValueError("invalid_saved_thread")
    try:
        pairing.verify_runtime(local)
        return
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, session.RuntimeIdentityMismatch):
        pass

    with installer.command_guard():
        journal = client.state / "journal.sqlite"
        if not journal.is_file() or journal.resolve() != journal:
            raise ValueError("saved_thread_unavailable")
        try:
            with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                runs = {run for (run,) in db.execute(PERSONS_RUNS)}
                saved = db.execute("SELECT 1 FROM profiles WHERE run=? LIMIT 1", (client.run,)).fetchone()
                # A project holds many threads. The folder of a private conversation holds that one alone.
                known = runs == {client.run} if private else client.run in runs
                if not known or not saved:
                    raise ValueError("invalid_saved_thread")
        except sqlite3.Error as error:
            raise ValueError("saved_thread_unavailable") from error
        session.connect_runtime(client, local.workspace)


_OFFLINE_TRUTHY = frozenset({"1", "true", "yes", "on"})
_OFFLINE_REFUSED_ACTIONS = frozenset({
    "keys-refresh",
    "reconcile",
    "desktop-swarm-detail",
    "desktop-swarm-cancel",
})


def _env_offline() -> bool:
    return (os.environ.get("SYNTH_CODE_OFFLINE") or "").strip().lower() in _OFFLINE_TRUTHY


def run(client, workspace, *, angel_action, angel_input, angel_block, offline=False, reopen_saved_thread=False):
    from ..auth_session.service import AuthSessionService
    from ..cli import CliInputError
    from . import bridge, owner, pairing
    from .index_setup import IndexSetupRefused
    from .state import Session
    from .storage import Local, canonical, decode

    env_offline = _env_offline()
    effective_offline = bool(offline) or env_offline
    try:
        if effective_offline and angel_action in _OFFLINE_REFUSED_ACTIONS:
            raise ValueError("offline")
        if angel_action == "auth-session":
            from ..auth_session.pipe import run_pipe_operation, serve_pipe_session

            if angel_block:
                raise ValueError("invalid_command")
            # Desktop helpers always pass CLI `--offline` to suppress release update checks while
            # keeping interactive auth working; strict zero-egress is gated by SYNTH_CODE_OFFLINE.
            service = AuthSessionService(offline=env_offline)
            if angel_input == "-":
                serve_pipe_session(sys.stdin.buffer, sys.stdout.buffer, service=service)
                return
            code = run_pipe_operation(angel_input.encode("utf-8"), sys.stdout.buffer, service=service)
            if code != 0:
                raise SystemExit(code)
            return
        local = Local(client, workspace)
        local.offline = effective_offline
        local.strict_offline = env_offline
        if reopen_saved_thread:
            if angel_action != "app" or not effective_offline:
                raise ValueError("invalid_saved_thread")
            _reopen_saved_thread(local)
        if angel_action == "app":
            app(local, sys.stdin.buffer, sys.stdout.buffer)
            return
        if angel_action == "serve":
            bridge.serve(local)
            return
        if angel_action == "display":
            from . import display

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
    "desktop-draft", "desktop-attachment", "desktop-thread", "desktop-send", "desktop-manager", "desktop-agent-send",
    "desktop-playbook", "desktop-agent-stop", "desktop-job-stop", "desktop-cancel", "desktop-steer",
    "desktop-decision", "desktop-decision-all", "desktop-options", "desktop-setting", "desktop-slash",
    "desktop-grants", "desktop-grant-folder", "desktop-grant-mode", "desktop-grant-revoke",
    "desktop-folder", "desktop-off-limits", "desktop-model-access", "desktop-security", "desktop-box",
    "desktop-leak", "desktop-auto-approve", "desktop-sites", "desktop-memory", "desktop-inline", "desktop-result",
    "desktop-queue-withdraw", "desktop-queue-steer", "desktop-wake-now",
    "desktop-comparison-pairs",
    "desktop-command-preview",
    "desktop-compact", "desktop-set-goal", "desktop-fork", "desktop-move-preview", "desktop-move",
    "desktop-export-markdown", *RECOVERY_ACTIONS,
    "desktop-box-workflow-detail", "desktop-box-workflow-stop", "desktop-box-workflow-changes",
    "desktop-thread-links", "desktop-thread-link-grant", "desktop-thread-link-revoke",
    "desktop-thread-send", "desktop-thread-inbox",
})
_SWARMS = frozenset({"desktop-swarm-detail", "desktop-swarm-cancel"}) if SWARMS_OFFERED else frozenset()
# What acts on the turn that runs reads it at the owner's cursor.
_AT_CURSOR = frozenset({"desktop-thread", "desktop-steer", "desktop-queue-withdraw", "desktop-queue-steer"})
# What gives an agent work. Without an account none of it leaves the app.
_AGENT_WORK = frozenset({
    "desktop-send", "desktop-manager", "desktop-agent-send", "desktop-playbook", "desktop-steer", "desktop-queue-steer",
    "desktop-wake-now", *RECOVERY_ACTIONS,
})
_APP_ACTIONS = frozenset({
    *_TEMPER_DAG,
    *_DESKTOP, *_SWARMS, "desktop-resume", "desktop-thread-states", "desktop-recorded-threads", "desktop-offers", "desktop-new-thread-model",
    "desktop-key-account", "desktop-opening-snapshot",
    "desktop-automation", "automation-action",
    "temper-stream-deploy", "temper-stream-receipt",
    *_MANAGER,
    *_PLUGINS_UI,
    *_AUTH_SESSION,
    *_RESEARCH_LITE,
    *_PORTALS_UI,
    *_NOTEBOOK,
    "snapshot", "answer", "defer", "panels", "pill", "present", "detach", "manager", "stop", "submit", "submitted",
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


def _read_workspace_grants(workspace):
    from .. import notebook_grants

    try:
        return notebook_grants.list_grants(workspace)
    except (OSError, ValueError):
        return {"workspace": str(workspace), "workspace_name": "", "grants": []}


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
    if delegation is not None and (status := panels.delegation_status()) is not None:
        label, recovery = status
        delegation["delegation_status"] = {"label": label, "recovery": recovery}
    activity_by_role = {}
    for fact in owner["side_activity"]:
        key = lifecycle.keys.get(fact["role"], fact["role"])
        activity_by_role.setdefault(key, fact)
    faults = {} if progress is None else side_turn_faults(client, events, activity_by_role)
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
        turn_id = (activity_by_role.get(uid) or {}).get("turn") or agent.last_turn
        fault_info = faults.get(turn_id) if agent.group == "side" and turn_id else None
        failure_text = (fault_info or {}).get("fault_label") or agent.failure
        if fields:
            if fault_info:
                for fk, fv in fault_info.items():
                    fields["progress"].setdefault(fk, fv)
            if failure_text:
                fields["progress"].setdefault("check", failure_text)
        rows.append({"id": uid, "name": agent.name[:100], "group": agent.group,
                     "parent": nodes.get(uid, {}).get("parent") or parents.get(uid, "core"),
                     "started": started, "elapsed_ms": agent.elapsed_ms,
                     "activity": (activity if agent.state == "Running" else agent.doing())[:160],
                     "status": agent.standing, "goal": agent.goal[:400],
                     "result": (failure_text or agent.result or agent.last_inference_summary)[:1200],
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
    result = sides[:64] if remaining <= 0 else sides + tasks[-remaining:]
    from .desktop_subagents import enrich_subagent_rows

    return enrich_subagent_rows(client, result)


def _enforce_temporal_order(items: list[dict]) -> list[dict]:
    """Enforce monotonic chronological ordering without crashing; logs and repairs out-of-order frames.

    The rows stay the same objects: live views and result cards are put on the row of their call by identity.
    """
    log = logging.getLogger(__name__)
    max_seq = max((row["seq"] for row in items if type(row.get("seq")) is int), default=0)
    indexed = []
    prev_in_seq: int | None = None
    inversions = 0
    for idx, row in enumerate(items):
        is_live = bool(row.get("_live"))
        if "_live" in row:  # the caller's row stays as it is
            row = {name: value for name, value in row.items() if name != "_live"}
        seq = row.get("seq")
        if type(seq) is int:
            if prev_in_seq is not None and seq < prev_in_seq:
                inversions += 1
            prev_in_seq = seq
            key = (seq, 1 if is_live else 0, idx)
        else:
            key = (max_seq + 1, 2, idx)
        indexed.append((key, row))
    if inversions:
        log.warning("Repaired %d temporal ordering inversion(s) across %d frame item(s)", inversions, len(items))
    indexed.sort(key=lambda pair: pair[0])
    ordered: list[dict] = []
    seen_exact: set[tuple[int, str, str, str]] = set()
    prev_seq: int | None = None
    for _, row in indexed:
        seq = row.get("seq")
        if type(seq) is int:
            dedup_key = (seq, str(row.get("recipient") or ""), str(row.get("role") or ""), str(row.get("text") or ""))
            if dedup_key in seen_exact:
                continue
            seen_exact.add(dedup_key)
            if prev_seq is not None and seq < prev_seq:
                log.warning("Clamping residual out-of-order seq %d < %d during temporal repair", seq, prev_seq)
                row["seq"] = prev_seq
                seq = prev_seq
            prev_seq = seq
        ordered.append(row)
    return ordered


def _desktop_turn_end(kind, outcome, fault):
    """Typed turn-end classification paired with `_desktop_turn_status` for Desktop rendering."""
    if kind == "input.not_delivered":
        return "not_sent"
    if kind != "turn.finished":
        return None
    if outcome == "cancelled":
        return "other"
    if outcome == "failed":
        if isinstance(fault, dict):
            if fault.get("code") in {"signed_out", "usage_limit_exceeded"}:
                return "other"
            from ..policy_config import classify_policy_fault

            if classify_policy_fault(fault) is not None:
                return "not_sent"
        return "failed"
    return None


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


# Only the two explicit admission notices from step_transport. Arbitrary provider text
# and token chunks never become an agent's display name or status.
_SLOT_NOTICES = {
    "Waiting for the local model…": "Waiting for local model",
    "Waiting for an available provider slot…": "Waiting for provider slot",
}


_LOCAL_LOCK_GUARD = threading.Lock()


def _local_lock(local) -> threading.RLock:
    """Return a per-`local` reentrant lock, attaching one lazily even for SimpleNamespace doubles."""
    lock = getattr(local, "_state_lock", None)
    if lock is not None:
        return lock
    with _LOCAL_LOCK_GUARD:
        lock = getattr(local, "_state_lock", None)
        if lock is None:
            lock = threading.RLock()
            local._state_lock = lock
        return lock


def _ensure_approval_coordinator(local):
    from ..structured_approvals import ApprovalCoordinator

    with _local_lock(local):
        coordinator = getattr(local, "approval_coordinator", None)
        if coordinator is None:
            coordinator = ApprovalCoordinator()
            local.approval_coordinator = coordinator
        return coordinator


class _EarlierMessagesView(list):
    """Per-request earlier messages list carrying its paired artifacts without mutating `local`."""

    __slots__ = ("calls", "events", "has_earlier", "notes")

    def __init__(
        self,
        messages: list[dict],
        *,
        events: tuple[dict, ...] = (),
        calls: dict | None = None,
        notes: set | None = None,
        has_earlier: bool = False,
    ) -> None:
        super().__init__(messages)
        self.events = events
        self.calls = dict(calls) if calls else {}
        self.notes = set(notes) if notes else set()
        self.has_earlier = bool(has_earlier)


def _desktop_live(local, cursor, active, journaled=()):
    """Share one transient TUI stream for the lifetime of this owner pipe.

    A stream that begins inside a turn opens with everything the turn wrote. JOURNALED has rows of their own already.
    """
    from ..transcript_frames import LiveTranscript
    from ..wire import FrameType, WireRefusal, decode_frame

    with _local_lock(local):
        if getattr(local, "desktop_subscription", None) is None:
            local.desktop_subscription = local.client.subscribe(after=cursor)
            local.desktop_stream = LiveTranscript()
            local.desktop_admission = {}
        stream = local.desktop_stream
        waits = {turn: label for turn, label in getattr(local, "desktop_admission", {}).items() if turn in active}
        for raw in local.desktop_subscription.drain():
            decoded = decode_frame(raw)
            if isinstance(decoded, WireRefusal):
                stream.reset()
                waits.clear()
                continue
            if decoded.type == FrameType.LIVE:
                frame = decoded.body["frame"]
                stream.observe(frame, cursor)
                if (turn := frame.get("turn")) in active:
                    if frame["kind"] == "turn.progress" and (label := _SLOT_NOTICES.get(frame["label"])):
                        waits[turn] = label
                    else:
                        waits.pop(turn, None)
            elif decoded.type == FrameType.EVENT:
                event = decoded.body["event"]
                stream.commit(event)
                if event["kind"] == "turn.finished":
                    waits.pop(event.get("turn"), None)
            elif decoded.type in (FrameType.RESYNCING, FrameType.DISCONNECTED):
                stream.reset()
                waits.clear()
        local.desktop_admission = waits
        for event in journaled:
            if event["kind"] == "message.completed" and event.get("turn") in active and event["payload"].get("message_id"):
                stream.commit(event)
        return [{"recipient": active[turn], "role": "agent", "streaming": True, "text": "".join(value.parts)[:8000]}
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
    with _local_lock(local):
        if not hasattr(local, "approval_closed"):
            local.approval_closed = set()
        return local.approval_closed


def _revoked_approvals(local, events=()) -> set[str]:
    """Effects whose plugin grant the owner revoked (`effect.invalidated {reason: grant_revoked}`), on LOCAL."""
    from collections.abc import Mapping

    with _local_lock(local):
        if not hasattr(local, "approval_revoked"):
            local.approval_revoked = set()
        for event in events:
            if not isinstance(event, Mapping) or event.get("kind") != "effect.invalidated":
                continue
            payload = event.get("payload")
            if (isinstance(payload, Mapping) and payload.get("reason") == "grant_revoked"
                    and isinstance(payload.get("effect"), str)):
                local.approval_revoked.add(payload["effect"])
        return set(local.approval_revoked)


def _superseded_approvals(local, events=()) -> set[str]:
    """Effects the runtime settled as replaced (`effect.superseded`), folded from EVENTS onto LOCAL."""
    from collections.abc import Mapping

    with _local_lock(local):
        if not hasattr(local, "approval_superseded"):
            local.approval_superseded = set()
        for event in events:
            if not isinstance(event, Mapping) or event.get("kind") != "effect.superseded":
                continue
            payload = event.get("payload")
            if isinstance(payload, Mapping) and isinstance(payload.get("effect"), str):
                local.approval_superseded.add(payload["effect"])
        return set(local.approval_superseded)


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


def _effective_permissions(owner, local=None):
    """Show the thread's permission mode or 'unavailable' for damaged grants."""
    from ..standing_approvals import GrantRule, read_grants

    if local is not None and getattr(local, "auto_allow", False):
        return "auto_allow"
    if local is not None and getattr(local, "pending_manual", False):
        return "manual"
    if local is not None and getattr(local, "pending_yolo", False):
        return "yolo"
    try:
        if any(g.rule is GrantRule.ALL for g in read_grants(owner)):
            return "auto_allow"
    except (ValueError, KeyError, TypeError):
        return "unavailable"
    if (owner.get("profile") or {}).get("permissions") == "yolo":
        return "yolo"
    return "manual"


def _permission_words(owner, local) -> str:
    """The mode, and that it waits: until the turn ends, the runtime keeps the mode that the turn began with."""
    waits = getattr(local, "pending_manual", False) or getattr(local, "pending_yolo", False)
    return _effective_permissions(owner, local) + (" (after turn)" if waits else "")


def _drain_auto_allow_approvals(local, client, owner) -> int:
    """Auto-approve pending effects in beta Auto-allow testing mode and arm the runtime `ALL` grant."""
    from ..approvals import ApprovalQueue, ApprovalScope, installing_with
    from ..edition import BUILD_EDITION, Edition, auto_approve_available
    from ..standing_approvals import is_auto_allow_protected
    from ..structured_approvals import (
        ApprovalAudience,
        ApprovalChoice,
        ApprovalDecision,
        build_effect_preview,
    )

    raw_edition = getattr(client, "edition", None) or BUILD_EDITION
    edition = raw_edition if isinstance(raw_edition, Edition) else Edition(raw_edition)
    if not auto_approve_available(edition):
        return 0
    coordinator = _ensure_approval_coordinator(local)
    queue = ApprovalQueue()
    queue.closed = _closed_approvals(local)
    queue.superseded = set(_superseded_approvals(local))
    queue.revoked = set(_revoked_approvals(local))
    queue.sync(client)
    run_id = getattr(client, "run", None) or owner.get("run") or "local-owner"
    audience = ApprovalAudience.OWNER if getattr(client, "viewer", None) is None else ApprovalAudience.VIEWER
    installs = getattr(local, "pack_installs", None)
    settled = 0
    for qcard in list(queue.cards):
        if is_auto_allow_protected(qcard):
            continue
        qpreview = build_effect_preview(qcard, run_id=run_id, edition=edition, audience=audience)
        if qpreview.persons_own:
            continue
        if ApprovalChoice.GRANT_ALL.value in qpreview.allowed_choices:
            choice = ApprovalChoice.GRANT_ALL.value
            scope = ApprovalScope.ALL
        elif ApprovalChoice.APPROVE.value in qpreview.allowed_choices:
            choice = ApprovalChoice.APPROVE.value
            scope = ApprovalScope.ONCE
        else:
            continue
        pages = tuple(range(1, max(1, len(qpreview.diff_pages)) + 1))
        adec = ApprovalDecision(
            decision_kind=qpreview.decision_kind,
            run_id=run_id,
            effect_id=qcard.effect,
            digest_sha256=qcard.digest,
            choice=choice,
            scope=scope,
            audience=audience,
            edition=edition,
            client_id="desktop",
            reviewed_pages=pages,
        )
        try:
            with nullcontext() if installs is None else installing_with(installs.approve):
                ev = coordinator.settle(client, qpreview, adec)
            if ev.recorded:
                settled += 1
        except (RuntimeError, ValueError, TypeError, OSError, KeyError) as err:
            logging.getLogger(__name__).debug("auto_allow settle skipped for %s: %s", qcard.effect, err)
    return settled


def _allow_in_batch(card, preview):
    """Match the button count to the requests the owner can settle together."""
    from ..standing_approvals import is_auto_allow_protected
    from ..structured_approvals import ApprovalChoice

    return (
        not is_auto_allow_protected(card)
        and not preview.persons_own
        and preview.total_pages == 1
        and ApprovalChoice.APPROVE.value in preview.allowed_choices
    )


def _desktop_batch(local, owner, args):
    """Preflight the visible requests before the first write. Never enlarge a selection on refresh."""
    from ..approvals import ApprovalQueue, ApprovalScope, installing_with
    from ..edition import BUILD_EDITION, Edition
    from ..structured_approvals import (
        ApprovalAudience,
        ApprovalChoice,
        ApprovalDecision,
        build_effect_preview,
    )

    if set(args) != {"epoch", "choice", "requests"} or args["choice"] not in ("approve", "deny"):
        raise ValueError("invalid_decision_all_choice")
    choice = args["choice"]
    requests = args["requests"]
    # The card displays its primary request and at most three queued previews.
    if not isinstance(requests, list) or not 2 <= len(requests) <= 4:
        raise ValueError("invalid_decision_selection")
    seen: set[str] = set()
    for item in requests:
        if (not isinstance(item, dict) or set(item) != {"effect", "digest"}
                or not all(isinstance(v, str) and v for v in item.values()) or item["effect"] in seen):
            raise ValueError("invalid_decision_selection")
        seen.add(item["effect"])

    client = local.client
    queue = ApprovalQueue()
    queue.closed = _closed_approvals(local)
    queue.superseded = set(_superseded_approvals(local))
    queue.revoked = set(_revoked_approvals(local))
    queue.sync(client)
    run_id = getattr(client, "run", None) or owner.get("run") or "local-owner"
    raw_edition = getattr(client, "edition", None) or BUILD_EDITION
    edition = raw_edition if isinstance(raw_edition, Edition) else Edition(raw_edition)
    audience = ApprovalAudience.OWNER if getattr(client, "viewer", None) is None else ApprovalAudience.VIEWER
    cards = list(queue.cards)[:len(requests)]
    changed = {"ok": False, "settled": 0, "status": "Requests changed · None answered"}
    if [{"effect": item.effect, "digest": item.digest} for item in cards] != requests:
        return changed
    previews = []
    for card in cards:
        preview = build_effect_preview(card, run_id=run_id, edition=edition, audience=audience)
        if choice not in preview.allowed_choices or (choice == ApprovalChoice.APPROVE.value and not _allow_in_batch(card, preview)):
            return changed
        previews.append(preview)

    _ensure_approval_coordinator(local)
    installs = getattr(local, "pack_installs", None)
    settled = 0
    for preview in previews:
        decision = ApprovalDecision(
            decision_kind=preview.decision_kind,
            run_id=run_id,
            effect_id=preview.effect_id,
            digest_sha256=preview.digest_sha256,
            choice=choice,
            scope=ApprovalScope.ONCE,
            audience=audience,
            edition=edition,
            client_id="desktop",
            reviewed_pages=(1,),
        )
        with nullcontext() if installs is None else installing_with(installs.approve):
            result = local.approval_coordinator.settle(client, preview, decision)
        if not result.recorded:
            break
        settled += 1
    verb = "Approved" if choice == ApprovalChoice.APPROVE.value else "Denied"
    complete = settled == len(requests)
    status = f"{verb} {settled} requests" if complete else f"{verb} {settled} of {len(requests)} requests"
    return {"ok": complete, "settled": settled, "status": status}


def _desktop_approval(client, owner, decision=None, coordinator=None, closed=None, superseded=None,
                      revoked=None, installs=None):
    """The focused approval card, or settle DECISION on it. INSTALLS takes the pack that it switches on.

    SUPERSEDED and REVOKED hold the effects the runtime settled (`effect.superseded`,
    `effect.invalidated`); those cards close themselves and a decision on one is refused as changed.
    """
    from ..approvals import OUTSIDE_WRITE_LABEL, SECURITY_LABEL, ApprovalQueue, ApprovalScope, installing_with
    from ..edition import BUILD_EDITION, Edition
    from ..standing_approvals import button_label, standing_note
    from ..structured_approvals import (
        ApprovalAudience,
        ApprovalChoice,
        ApprovalContractError,
        ApprovalCoordinator,
        ApprovalDecision,
        DecisionKind,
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
        read_whole = preview.with_reviewed_pages(range(1, preview.total_pages + 1))
        wire["offers_all"] = ApprovalChoice.GRANT_ALL.value in read_whole.allowed_choices
        if note := standing_note(card.standing):
            wire["access_label"] = f"{wire['access_label']} · {note}"
        if card.advice is not None:
            wire["access_label"] = f"{wire['access_label']} · {card.advice.line}"
        if ApprovalChoice.GRANT_TOOL.value in preview.allowed_choices:
            wire["standing_label"] = button_label(card.source_tool)
        if card.fault is None and (read := card.read_label) is not None:
            # `invoice-reconcile · read · invoices.csv`; the request JSON stays in the review details.
            wire |= {"action_label": "", "target_label": read}
        if (automation := card.automation) is not None:
            wire |= {"action_label": automation.title, "target_label": automation.label}
        if (security := card.security) is not None:
            wire |= {"action_label": f"{SECURITY_LABEL} ·", "target_label": security.title}
        if (outside := card.outside) is not None:
            wire |= {"action_label": f"{OUTSIDE_WRITE_LABEL} ·", "target_label": outside.title}
        if card.asked_by:
            wire["action_label"] = " · ".join(filter(None, (card.asked_by, wire["action_label"])))
        pending_queue = []
        for qcard in queue.cards:
            qpreview = preview if qcard is card else build_effect_preview(qcard, run_id=run_id, edition=edition, audience=audience)
            qexists = None if qcard.source_action else qcard.before is not None
            qlabel = effect_label(qcard.source_action, qcard.path, exists=qexists, context=_plugin_context(qcard))
            qdict = qpreview.to_desktop_dict() | qlabel.to_wire()
            qtitle = str(
                qdict.get("action_summary")
                or " ".join(p for p in (qdict.get("action_label"), qdict.get("target_label") or qdict.get("target_path")) if p)
                or qcard.path
                or qcard.effect
            ).strip()
            pending_queue.append({
                "effect": qcard.effect,
                "digest": qcard.digest,
                "title": qtitle[:240],
                "action_label": str(qdict.get("action_label") or ""),
                "target_label": str(qdict.get("target_label") or qdict.get("target_path") or ""),
                "asked_by": str(qcard.asked_by or "Core"),
                "can_allow": _allow_in_batch(qcard, qpreview),
            })
        wire["pending_queue"] = pending_queue
        wire["queue_count"] = len(pending_queue)
        return wire

    required_keys = {"epoch", "effect", "digest", "choice"}
    optional_keys = {"reviewed_pages", "reviewed_charge", "scope", "client_id"}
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
    # Old quick-allow messages also claim page one. Only the review sheet returns the displayed charge.
    if (
        preview.decision_kind is DecisionKind.PAID_PROPOSAL
        and choice == ApprovalChoice.APPROVE.value
        and (not preview.spend_cap or decision.get("reviewed_charge") != preview.spend_cap)
    ):
        raise ApprovalContractError("approval_preview_incomplete", "review the current charge")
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
        OwnerSteerStatus.REJECTED, OwnerSteerStatus.WITHDRAWN, OwnerSteerStatus.UNKNOWN,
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


def _answering_models(events, active):
    """The model of each open turn. It stays for the whole turn, whatever is chosen meanwhile."""
    return {active[event["turn"]]: event["payload"]["model"] for event in events
            if event["kind"] == "turn.reserved" and event.get("turn") in active and event["payload"].get("model")}


def _desktop_model_settings(targets, answering=None):
    """Project effective settings from the owner snapshot without querying providers.

    `answering` is the model of the open turn, where another one is chosen for the next."""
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
        if (now := (answering or {}).get(role)) and now != target["model"]:
            result[role]["answering"] = now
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
    if not model or provider not in subscriptions.ROUTE_BINDINGS.values():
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
    for provider, ids in targets["core"].get("supported_by_provider", {}).items():
        try:
            if (found := by_provider(provider)) not in (None, SYNTH) and not subscriptions.signed_in(found.key):
                reasons.append(f"{found.label} sign-in required")
                continue
            if provider == "reflection-subscription" and not subscriptions.reflection_signed_in():
                reasons.append("Reflection API key not configured")
                continue
            if provider == "on-device" and not subscriptions.on_device_on():
                continue
            kept = model_refresh.kept_models(client, provider)
            models = {name: row for name, row in kept.items() if name in ids and row["selectable"]}
            if models:
                catalogs[provider] = models
            else:
                reasons.append(f"{format_provider_label(provider)} · No eligible models")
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
                key = next((k for k, v in subscriptions.ROUTE_BINDINGS.items() if v == provider), None)
                if key:
                    token = digest(canonical(["provider", role, provider]))
                    if apply and args["value"] == token:
                        status = subscriptions.assign(client, f"set {key} side", owner["profile"],
                                                      owner["profile_revision"])
                        return {"status": status}
                    providers.append({"role": role, "title": format_provider_label(provider), "value": token,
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
                                    "provider": format_provider_label(provider),
                                    "effort": (effort or "standard").title(), "value": token,
                                    "active": active})
    if apply:
        raise ValueError("model_unavailable")
    return {"revision": revision, "agents": choices, "tiers": tiers, "providers": providers,
            "roles": [role for role in targets if role != "core"], "unavailable": reasons}


def _standing_rows(owner):
    """The approvals that stand for later requests of one tool, as the message bar and its menu show them."""
    from ..standing_approvals import GrantRule, grant_line, read_grants

    return [{"seq": grant.seq, "tool": grant.tool, "line": grant_line(grant)}
            for grant in read_grants(owner) if grant.rule is GrantRule.TOOL]


def _desktop_picker(local, owner, target, action, args):
    """Use the terminal's owner-only Core pickers. Keep side bindings independent."""
    from .. import model_picker, model_refresh, permission_mode, slash, standing_approvals, subscriptions
    from ..core_accounts import signed_out_providers
    from . import approvals_off, picker_bridge

    client = local.client
    picker_bridge.validate_picker_args(action, args)
    field = args["field"]
    apply = action == "desktop-setting"
    revision = picker_bridge.settings_revision(client.run, args["epoch"], owner, target)
    value = args.get("value")
    if apply and revision != args["revision"]:
        raise ValueError("desktop_settings_changed")
    if apply and field in ("permissions", "standing", "provider") and not isinstance(value, str):
        raise ValueError("desktop_settings_changed")
    if field == "standing":
        if not apply or not value.isdecimal():
            raise ValueError("invalid_arguments")
        return {"status": standing_approvals.stop_one(client.send, int(value))}
    if field == "permissions":
        from ..edition import auto_approve_available

        modes = permission_mode.available(client.edition)
        perm_options = {mode.value: mode.label for mode in modes}
        if auto_approve_available(client.edition):
            perm_options["auto_allow"] = "Auto-allow · Auto-approve all requests (testing)"
        if not apply:
            current = (
                "auto_allow" if getattr(local, "auto_allow", False) else
                "manual" if getattr(local, "pending_manual", False) else
                "yolo" if getattr(local, "pending_yolo", False) else
                approvals_off.mode(owner).value
            )
            return {"revision": revision, "current": current,
                    "permissions": perm_options, "standing": _standing_rows(owner)}
        if value not in perm_options:
            raise ValueError("permission_mode_unavailable")
        if value == "auto_allow":
            local.auto_allow = True
            local.pending_manual = False
            try:
                slash.permissions(client, owner["profile"], owner["profile_revision"], "yolo")
                local.pending_yolo = False
            except (RuntimeError, ValueError, OSError) as err:
                if "profile_boundary_busy" in str(err):
                    local.pending_yolo = True
                else:
                    logging.getLogger(__name__).debug("auto_allow yolo profile update skipped: %s", err)
            _drain_auto_allow_approvals(local, client, owner)
            return {"status": "Permissions · Auto-allow"}
        was_auto = getattr(local, "auto_allow", False)
        local.auto_allow = False
        if was_auto:
            from ..standing_approvals import stop as stop_grants

            try:
                stop_grants(client.send, None)
            except (RuntimeError, ValueError, OSError) as err:
                raise ValueError("standing_grants_not_cleared") from err
        if value == permission_mode.PermissionMode.MANUAL.value:
            local.pending_yolo = False
            try:
                status = approvals_off.ask_again(client, owner)
                local.pending_manual = False
                return {"status": status}
            except Exception as err:
                if "profile_boundary_busy" in str(err):
                    local.pending_manual = True
                    local.pending_yolo = False
                    return {"status": "Permissions · Manual (after turn)"}
                raise
        local.pending_manual = False
        try:
            status = slash.permissions(client, owner["profile"], owner["profile_revision"], value)
            if value == "yolo":
                local.pending_yolo = False
            return {"status": status}
        except Exception as err:
            if value == "yolo" and "profile_boundary_busy" in str(err):
                local.pending_yolo = True
                local.pending_manual = False
                return {"status": "Permissions · YOLO (after turn)"}
            raise
    if not target or target.get("role") != "core" or not target.get("model"):
        raise ValueError("desktop_model_unavailable")
    if apply and owner["profile"].get("core") != target.get("provider"):
        raise ValueError("desktop_settings_changed")
    provider = next((key for key, name in subscriptions.ROUTE_BINDINGS.items() if name == target.get("provider")), None)
    if field == "provider":
        if not apply or not provider or value not in subscriptions.ROUTE_BINDINGS:
            raise ValueError("provider_unavailable")
        dest_provider = subscriptions.ROUTE_BINDINGS[value]
        if not owner.get("profile_revision"):
            raise ValueError("No active profile")
        supported = target.get("supported_by_provider")
        if isinstance(supported, Mapping) and dest_provider not in supported:
            raise ValueError("provider_unavailable")
        subscriptions.require_signed_in(dest_provider)
        if value != provider:
            dest_rows = model_refresh.kept_models(client, dest_provider)
            if not any(isinstance(row, Mapping) and row.get("selectable", True) for row in dest_rows.values()):
                dest_rows = model_refresh.selectable_models(client, dest_provider)
            allowed_ids = supported.get(dest_provider) if isinstance(supported, Mapping) else None
            selectable_ids = [
                model_id
                for model_id, row in dest_rows.items()
                if isinstance(row, Mapping)
                and row.get("selectable", True)
                and (not allowed_ids or model_id in allowed_ids)
            ]
            if not selectable_ids:
                raise ValueError("model_unavailable")
            compacted = slash.compact_before_model_switch(client)
            subscriptions.require_signed_in(dest_provider)
        else:
            compacted = None
        status = subscriptions.assign(
            client,
            f"set {value} {subscriptions.core_scope(owner['profile'], value)}",
            owner["profile"],
            owner["profile_revision"],
        )
        return {"status": f"{status} · Compacted" if compacted else status, "compacted": compacted is not None}
    if apply and field in ("speed", "effort"):
        if (args.get("provider_id", target["provider"]) != target["provider"]
                or args.get("model_id", target["model"]) != target["model"]):
            raise ValueError("desktop_settings_changed")
        subscriptions.require_signed_in(target["provider"])
    if apply and field == "model" and args.get("provider_id", target["provider"]) == target["provider"]:
        subscriptions.require_signed_in(target["provider"])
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
        signed_out = signed_out_providers()
        return picker_bridge.build_picker_snapshot(
            local, owner, target, revision, picker.details, picker.models,
            provider_key=provider,
            signed_out=signed_out,
            role=args.get("role", "core"),
            others=picker_bridge.other_providers(client, target, signed_out, picker_bridge.offered_models),
        )
    return picker_bridge.apply_picker_mutation(local, owner, target, picker, args)


def _desktop_slash(local, owner, targets, args):
    """Execute one desktop composer slash command against the live run."""
    from .. import account_models, subscriptions

    name = str(args.get("name") or "").strip().lower()
    rest = str(args.get("rest") or "").strip()
    client = local.client
    core_target = targets.get("core") or {}
    core_provider = core_target.get("provider") or (owner.get("profile") or {}).get("core") or subscriptions.INKLING
    core_model = core_target.get("model") or ""
    core_effort = core_target.get("effort") or ""

    if name in {"plan", "goal"}:
        current = run_plan.command(client, name, rest)
        plan = current["plan"]
        return {"status": run_plan.summary(plan) if plan else "No current plan", "run_plan": current}

    if name in {"yolo", "manual", "auto_allow", "auto-allow", "autoallow", "permissions"}:
        from . import picker_bridge

        raw_val = name if name != "permissions" else rest
        val = raw_val.strip().lower().replace("-", "_")
        if val == "autoallow":
            val = "auto_allow"
        if val not in {"yolo", "manual", "auto_allow"}:
            return {"status": f"Permissions · {_permission_words(owner, local)}"}
        epoch = owner.get("epoch", 0)
        revision = picker_bridge.settings_revision(client.run, epoch, owner, core_target)
        return _desktop_picker(
            local, owner, core_target, "desktop-setting",
            {"field": "permissions", "value": val, "epoch": epoch, "revision": revision},
        )

    if name in {"effort", "model"} and rest and owner["profile"].get("core") != core_provider:
        raise ValueError("desktop_settings_changed")

    if name == "effort":
        from ..effort_state import EffortState
        val = rest.lower()
        if val == "cancel":
            current_eff = core_target.get("effort")
            if not current_eff or core_target.get("pending_effort") is None:
                raise ValueError("no_pending_effort")
            account_models.checked_offer(client, core_provider, core_model, current_eff)
            client.send("set_model", role="core", provider=core_provider, model=core_model or None, effort=current_eff)
            return {"status": "Pending effort canceled", "apply_timing": "immediate"}
        valid_efforts = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
        if val not in valid_efforts:
            raise ValueError("effort must be one of: none, minimal, low, medium, high, xhigh, max")
        account_models.checked_offer(client, core_provider, core_model, val)
        receipt = client.send("set_model", role="core", provider=core_provider, model=core_model or None, effort=val)
        state = EffortState.of(receipt) if isinstance(receipt, dict) else None
        word = _effort_word(val)
        if state and state.pending is not None:
            when = "next compaction" if state.pending.applies.value == "after_compaction" else "next turn"
            return {"status": f"Queued · Effort → {word} ({when})", "apply_timing": state.pending.applies.value}
        return {"status": f"Effort · {word}", "apply_timing": "immediate"}

    if name == "model":
        if not rest:
            return {"status": f"{core_model or core_provider} ({core_effort or 'default'})"}
        parts = rest.split()
        if len(parts) > 2:
            raise ValueError("invalid_arguments")
        chosen_provider, chosen_model = account_models.slash_model(client, parts[0])
        effort = parts[1].lower() if len(parts) == 2 else None
        row = account_models.checked_offer(client, chosen_provider, chosen_model, effort)
        if effort is None:
            if chosen_provider == core_provider and core_effort in row.get("efforts", ()):
                effort = core_effort
            else:
                effort = row.get("default")
                account_models.validate_choice(row, effort)
        if chosen_provider != core_provider and not owner.get("profile_revision"):
            raise ValueError("No active profile")
        from .. import slash as _slash

        compacted = (
            _slash.compact_before_model_switch(client)
            if (chosen_provider, chosen_model) != (core_provider, core_model)
            else None
        )
        if chosen_provider != core_provider:
            profile = dict(owner["profile"])
            profile["core"] = chosen_provider
            subscriptions.require_signed_in(chosen_provider)
            activation = client.send("configure", profile=profile, expected_revision=owner["profile_revision"])
            if not activation or activation.get("active") is not True:
                raise ValueError("Provider profile was not activated")
        client.send("set_model", role="core", provider=chosen_provider, model=chosen_model, effort=effort)
        return {"status": f"Model · {chosen_model}" + (" · Compacted" if compacted else ""), "compacted": compacted is not None}

    if name == "login" and rest in ("local", "local off"):
        return {"status": subscriptions.synth_login(rest)}

    if name == "compact":
        from uuid import uuid4

        from .. import slash as _slash

        note = _slash.compact(client, f"compact-{uuid4().hex[:12]}")
        return {"status": note}

    if name == "status":
        perms = _permission_words(owner, local).capitalize()
        open_subs = sum(1 for n in owner.get("nodes", ()) if n.get("class") == "subagent" and n.get("state") == "open")
        parts = [core_model or core_provider, core_effort.capitalize() if core_effort else "", perms]
        if open_subs:
            parts.append(f"{open_subs} open subagents")
        return {"status": " · ".join(p for p in parts if p)}

    if name == "grant":
        from .. import notebook_grants

        if not rest:
            raise ValueError("Usage: /grant [--write] <path> (or /grant rw|ro|remove <alias>)")
        parts = rest.split(None, 1)
        head_tok = parts[0].lower()
        if head_tok in {"remove", "revoke", "rm"} and len(parts) == 2:
            res = notebook_grants.revoke_grant(local.workspace, parts[1].strip())
            return {"status": res["status"], "workspace_grants": notebook_grants.list_grants(local.workspace)}
        if head_tok in {"rw", "write", "--write", "--rw"} and len(parts) == 2:
            target = parts[1].strip()
            existing = {g["alias"]: g for g in notebook_grants.list_grants(local.workspace)["grants"]}
            if target in existing and not target.startswith(("/", "~", ".")):
                res = notebook_grants.set_grant_mode(local.workspace, target, writable=True)
            else:
                res = notebook_grants.grant_folder(local.workspace, target, writable=True)
            return {"status": res["status"], "grant": res, "workspace_grants": notebook_grants.list_grants(local.workspace)}
        if head_tok in {"ro", "readonly", "--ro"} and len(parts) == 2:
            target = parts[1].strip()
            existing = {g["alias"]: g for g in notebook_grants.list_grants(local.workspace)["grants"]}
            if target in existing and not target.startswith(("/", "~", ".")):
                res = notebook_grants.set_grant_mode(local.workspace, target, writable=False)
            else:
                res = notebook_grants.grant_folder(local.workspace, target, writable=False)
            return {"status": res["status"], "grant": res, "workspace_grants": notebook_grants.list_grants(local.workspace)}
        res = notebook_grants.grant_folder(local.workspace, rest, writable=False)
        return {"status": res["status"], "grant": res, "workspace_grants": notebook_grants.list_grants(local.workspace)}

    if name == "grants":
        from .. import notebook_grants

        payload = notebook_grants.list_grants(local.workspace)
        grants = payload["grants"]
        if not grants:
            return {"status": "No granted folders", "workspace_grants": payload}
        names = ", ".join(f"{g['alias']} ({g['mode'].upper()})" for g in grants[:5])
        extra = f" +{len(grants) - 5}" if len(grants) > 5 else ""
        return {"status": f"Granted: {names}{extra}", "grants": grants, "workspace_grants": payload}

    if name in {"subagent", "subagents"}:
        from uuid import uuid4

        from ..live_turns import submit_core_turn
        from .desktop_subagents import handle_subagent_slash

        return handle_subagent_slash(
            client,
            owner,
            rest,
            submit_core_fn=lambda text: submit_core_turn(client, text, uuid4().hex),
            active_agents=_desktop_agents(client, owner, []),
        )

    if name in {"swarm", "temper", "jesterky"}:
        if not SWARMS_OFFERED:
            raise ValueError("swarms_not_offered")
        from pathlib import Path

        from ..jesterky_swarms import cancel_swarm, discover_harnesses, launch_swarm, list_swarms
        from .desktop_watch import parse_swarm_slash

        state_dir = Path(client.state) if getattr(client, "state", None) else None
        parsed = parse_swarm_slash(name, rest)
        action_kind = parsed["action"]
        if action_kind == "status":
            harnesses = discover_harnesses().get("harnesses", {})
            ready = [k for k, info in harnesses.items() if info.get("available") and k != "command"]
            runs = list_swarms(workspace=local.workspace, run=client.run)
            active_n = sum(1 for r in runs if r.get("state") == "running")
            summary = f"{len(runs)} swarms ({active_n} running) · harnesses: {', '.join(ready) or 'none'}"
            return {"ok": True, "status": summary, "swarms": runs[:10], "harnesses": ready}

        if action_kind == "cancel":
            res = cancel_swarm(parsed["swarm_id"])
            return {"ok": True, "status": f"Cancelled {res['swarm_id']}", "swarm": res}

        if action_kind == "refuse":
            return parsed["response"]

        kind, harness, model_arg, goal = parsed["kind"], parsed["harness"], parsed["model"], parsed["goal"]
        snap = launch_swarm(
            goal,
            kind=kind,
            template="proof_quorum" if kind == "temper" else "parallel_map",
            harness=harness,
            model=model_arg,
            workspace=local.workspace,
            run=client.run,
            state_dir=state_dir,
            background=True,
        )
        swarm_name = {"temper": "Temper", "jesterky": "Jesterky"}.get(kind, "Agent")
        return {
            "ok": True,
            "status": f"Launched {swarm_name} swarm {snap['swarm_id']} ({harness}{f':{model_arg}' if model_arg else ''})",
            "swarm": snap,
        }

    if name == "context":
        from .. import context_panel, session_status

        core_label = core_model or core_provider
        model = context_panel.gather(client.run, owner, local.workspace, core_label, state=getattr(client, "state", None))
        fill = session_status.fill_of(owner, core_label)
        fill_part = f"{fill.percent}%" if fill is not None else "n/a"
        sources_n = len(getattr(model, "sources", ()) or ())
        return {
            "status": f"Context · {fill_part} fill · {sources_n} sources",
            "context_json": context_panel.to_json(model),
        }

    if name == "skills":
        skills = owner.get("skills") or []
        names = [str(s.get("name") or s.get("id") or s) if isinstance(s, dict) else str(s) for s in skills]
        if not names:
            return {"status": "Skills · None loaded", "skills": []}
        shown = ", ".join(names[:5])
        extra = f" +{len(names) - 5}" if len(names) > 5 else ""
        return {"status": f"Skills ({len(names)}): {shown}{extra}", "skills": names}

    if name == "mcp":
        from ..edition import Feature, require_feature

        require_feature(Feature.MCP)
        from .. import terminal_mcp

        grants = terminal_mcp.WorkspaceGrants(local.workspace)
        host = terminal_mcp.ModuleHost()
        if not rest:
            rows = terminal_mcp.rows(host, grants)
            if not rows:
                return {"status": "MCP · No servers configured", "servers": []}
            summary = ", ".join(f"{r.id} ({r.auth} · {terminal_mcp.server_access(r)})" for r in rows[:4])
            extra = f" +{len(rows) - 4}" if len(rows) > 4 else ""
            detail = "\n".join(terminal_mcp.server_line(row) for row in rows[:4])
            return {"status": f"MCP · {summary}{extra}", "detail": detail}
        parts = rest.split()
        if len(parts) != 2:
            raise ValueError("Usage: /mcp [login|tools|enable|disable|logout ID]")
        _is_overlay, text = terminal_mcp.run(parts[0], parts[1], host, grants)
        first_line = text.splitlines()[0] if text else f"MCP · {parts[0]} {parts[1]}"
        return {"status": first_line, "detail": text}

    if name == "throttle":
        from pathlib import Path

        from ..bandwidth_governor import handle_throttle_command

        state_dir = Path(client.state) if getattr(client, "state", None) else Path(local.workspace) / ".synth-code"
        return handle_throttle_command(rest, state_dir=state_dir).to_dict()

    if name == "thread":
        from pathlib import Path

        from ..thread_links import handle_thread_command

        state_dir = Path(client.state) if getattr(client, "state", None) else Path(local.workspace) / ".synth-code"
        runs = [{"run": r} for r in (owner.get("runs") or ())]
        result = handle_thread_command(
            rest,
            state_dir=state_dir,
            current_run=client.run,
            workspace=Path(local.workspace),
            known_runs=runs,
            is_viewer=client.viewer is not None,
        )
        first_line = str(result.get("text") or "Thread links").splitlines()[0]
        return {"status": first_line, "detail": result.get("text", ""), **result}

    if name == "help":
        return {"status": "Commands: /goal /plan /model /effort /yolo /auto-allow /manual /throttle /thread /context /skills /mcp /copy /grant /grants /security /off-limits /box /leak /auto-approve /inspector /cancel /steer /subagents /manager /status /new /compact"}

    raise ValueError(f"Unknown slash command: /{name}")


def _desktop_roster_events(local, epoch, owner, events):
    """Keep compact node lifecycle facts across the transcript's moving boundary."""
    from collections import deque

    from ..agent_state import lifecycle_fields
    from ..side_panel import profile_side_agents

    if not events:
        return events
    key = (local.client.run, epoch)
    first, last = events[0]["seq"], events[-1]["seq"]
    with _local_lock(local):
        previous, cursor, facts = getattr(local, "desktop_roster", (None, 0, ()))
        facts = tuple(facts)
        capacity_key, cached_capacity = getattr(local, "desktop_delegation_facts", (None, {}))
        cached_capacity = dict(cached_capacity)
    if previous != key or cursor < first - 1 or cursor > last:
        cursor, facts = 0, ()
    roles = {node["id"] for node in owner["nodes"] if node["class"] == "subagent"}
    profile = owner.get("profile") or {}
    sides = set(profile_side_agents(profile))
    if profile.get("side"):
        sides.update(("side", "advisor"))
    kept = deque(maxlen=512)
    capacity = (
        {scope: event for scope, event in cached_capacity.items() if event["seq"] <= last} if capacity_key == key else {}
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
    with _local_lock(local):
        local.desktop_roster = (key, last, tuple(kept))
        local.desktop_delegation_facts = (key, dict(capacity))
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
    from .opening import OPENING_KIND, opening_text, opens

    if not events:
        return None
    first = events[0]["seq"]
    key = (local.client.run, epoch)
    with _local_lock(local):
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
            if title := desktop_branch.opening(event["kind"], data):
                opening = {"seq": event["seq"], "recipient": "core", "text": title}
                with _local_lock(local):
                    local.desktop_opening = (key, opening)
                return opening
            if event["kind"] == OPENING_KIND and opens(data, recipients):
                projected = (event.get("history_change") or {}).get("upsert") or data
                opening = {"seq": event["seq"], "recipient": data["target"],
                           "text": opening_text({**data, **projected})}
                with _local_lock(local):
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


def _effort_word(value) -> str:
    s = str(value or "").strip().lower()
    if s == "xhigh":
        return "XHigh"
    return s.capitalize() if s else ""


def _checkpoint_message_seqs(events) -> set[int]:
    """Identify internal compaction checkpoint `message.completed` events that must not leak into chat."""
    # Today the runtime maps older checkpoint messages by receipt. Detached
    # journals can predate that mapping. A heading, length or another turn's
    # checkpoint must never hide a regular answer.
    suppressed: set[int] = set()
    writing: set[str | None] = set()
    for event in events:
        kind, turn, data = event["kind"], event.get("turn"), event["payload"]
        if kind == "step.checkpoint_requested":
            writing.add(turn)
        elif kind in ("step.checkpoint_applied", "step.closed", "turn.finished"):
            writing.discard(turn)
        elif (kind == "message.completed" and turn in writing
              and _desktop_role(data.get("role") or event.get("actor")) == "core"):
            suppressed.add(event["seq"])
    return suppressed


def _read_active_turn_steps(client, active_turn: str, before: int, limit: int = 120):
    """Recover recent Core steps just before the live desktop window."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from ..limits import LIMITS

    state = getattr(client, "state", None)
    if state is None or getattr(client, "viewer", None) is not None or not active_turn or before <= 1:
        return []
    if not 1 <= limit <= 120:
        raise ValueError("invalid active step window")
    # The input caused the reservation, the reservation caused each request and
    # the request caused its answer. Only the recorded turn covers all three.
    sql = """
        SELECT e.seq,e.kind,e.payload,t.at,m.actor,e.cause
        FROM fact_metadata m
        JOIN events e USING (run,seq)
        LEFT JOIN event_time t USING (run,seq)
        JOIN turns r ON r.run=m.run AND r.id=m.turn AND r.role='core'
        WHERE m.run=? AND m.turn=? AND m.seq<?
          AND e.kind IN ('step.requested','step.answered','tool.started','tool.finished')
        ORDER BY m.seq DESC LIMIT ?
    """
    events = []
    remaining = LIMITS.transport_response_bytes_max
    try:
        journal = Path(state).resolve() / "journal.sqlite"
        if not journal.is_file() or journal.is_symlink():
            return []
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            for seq, kind, raw, at, actor, cause in db.execute(sql, (client.run, active_turn, before, limit)):
                if not isinstance(raw, str) or not isinstance(actor, str):
                    return []
                remaining -= len(raw.encode()) + len(actor.encode())
                if remaining < 0:
                    break
                payload, ref = json.loads(raw), json.loads(actor)
                if not isinstance(payload, dict) or not isinstance(ref, dict):
                    return []
                events.append({"seq": seq, "kind": kind, "actor": "core", "actor_ref": ref, "cause": cause,
                               "turn": active_turn, "at": at, "payload": payload})
    except (sqlite3.Error, OSError, ValueError):
        return []
    events.reverse()
    return events


def _token_count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _extract_step_usage(usage) -> tuple[int | None, int | None, int | None, int | None, int | None]:
    """Return (input_tokens, output_tokens, cached_tokens, reasoning_tokens, ttft_ms) from a receipt usage dict."""
    if not isinstance(usage, dict):
        return None, None, None, None, None
    inp = _token_count(usage.get("input_tokens"))
    out = _token_count(usage.get("output_tokens"))
    cached = None
    in_det = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    if isinstance(in_det, dict) and type(in_det.get("cached_tokens")) is int:
        cached = in_det["cached_tokens"]
    elif type(usage.get("cached_tokens")) is int:
        cached = usage["cached_tokens"]
    elif type(usage.get("cache_read_input_tokens")) is int:
        cached = usage["cache_read_input_tokens"]
    reasoning = None
    out_det = usage.get("output_tokens_details") or usage.get("completion_tokens_details")
    if isinstance(out_det, dict) and type(out_det.get("reasoning_tokens")) is int:
        reasoning = out_det["reasoning_tokens"]
    elif type(usage.get("reasoning_tokens")) is int:
        reasoning = usage["reasoning_tokens"]
    ttft_ms = usage.get("ttft_ms") if type(usage.get("ttft_ms")) is int and usage.get("ttft_ms") >= 0 else None
    return inp, out, _token_count(cached), _token_count(reasoning), ttft_ms


def _turn_telemetry(events):
    """Compute per-turn TPS, TTFT (ms), cache hit %, thinking tokens, and per-call thinking/duration."""
    requested_ts = {}
    tool_start_ts = {}
    call_thinking = {}
    call_duration_ms = {}
    turn_stats = {}
    turn_roles = {}
    role_tps = {}
    for event in events:
        kind = event.get("kind")
        data = event.get("payload") or {}
        turn = event.get("turn")
        if kind in {"turn.reserved", "turn.started", "turn.finished"} and turn and isinstance(data.get("role"), str):
            turn_roles[turn] = data["role"]
        ts = _parse_iso_ts(event.get("at"))
        if not turn:
            continue
        if kind == "step.requested" and ts is not None:
            step = data.get("step")
            if isinstance(step, int):
                requested_ts[(turn, step)] = ts
        elif kind == "step.answered":
            step = data.get("step")
            receipt = data.get("receipt") or {}
            usage = receipt.get("usage")
            inp, out, cached, reasoning, ttft_ms = _extract_step_usage(usage)
            st = turn_stats.setdefault(turn, {
                "out": 0, "secs": 0.0, "inp": 0, "cached": 0, "cache_complete": True,
                "ttft_sum": 0.0, "ttft_cnt": 0, "think": 0, "model": None,
            })
            if isinstance(receipt.get("model"), str) and receipt["model"]:
                st["model"] = receipt["model"]
            if inp is None or cached is None:
                st["cache_complete"] = False
            else:
                st["inp"] += inp
                st["cached"] += cached
            if reasoning is None:
                st["think"] = None
            else:
                if st["think"] is not None:
                    st["think"] += reasoning
                fcs = data.get("function_calls") or ()
                for fc in fcs:
                    if isinstance(fc, dict) and fc.get("call_id"):
                        call_thinking[(turn, fc["call_id"])] = reasoning
                        break
            start = requested_ts.get((turn, step)) if isinstance(step, int) else None
            if ts is not None and start is not None and ts > start:
                dt = ts - start
                if out is not None and out > 0:
                    st["out"] += out
                    st["secs"] += dt
                    if st["secs"] >= 0.05:
                        role = turn_roles.get(turn)
                        if role:
                            role_tps[role] = round(st["out"] / st["secs"], 1)
            if ttft_ms is not None:
                st["ttft_sum"] += ttft_ms
                st["ttft_cnt"] += 1
        elif kind == "tool.started" and ts is not None:
            tid = data.get("tool_id")
            if tid:
                tool_start_ts[(turn, tid)] = ts
        elif kind == "tool.finished" and ts is not None:
            tid = data.get("tool_id")
            s_ts = tool_start_ts.get((turn, tid)) if tid else None
            if s_ts is not None and ts >= s_ts:
                call_duration_ms[(turn, tid)] = round((ts - s_ts) * 1000.0)

    per_turn = {}
    for turn, st in turn_stats.items():
        info = {}
        if st["out"] > 0 and st["secs"] >= 0.05:
            info["tps"] = round(st["out"] / st["secs"], 1)
        if st["ttft_cnt"] > 0:
            info["ttft_ms"] = round(st["ttft_sum"] / st["ttft_cnt"])
        if st["cache_complete"] and st["inp"] > 0:
            info["cache_hit_pct"] = round(min(100.0, 100.0 * st["cached"] / st["inp"]), 1)
        if st["think"] is not None:
            info["thinking_tokens"] = st["think"]
        if st["model"]:
            info["model"] = st["model"]
        if info:
            per_turn[turn] = info
    return per_turn, role_tps, call_thinking, call_duration_ms


def _desktop_message(client, event, recipient, recipients=SHIPPED_RECIPIENTS):
    from ..history_wire import message_text, shown_input
    from .desktop_export import preview

    data = event["payload"]
    projected = (event.get("history_change") or {}).get("upsert") or data
    if event["kind"] in desktop_branch.KINDS:
        if "core" not in recipients or not (row := desktop_branch.message(client, event)):
            return None
        return preview(row)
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
    row = {"seq": event["seq"], "turn": event.get("turn"), "recipient": recipient,
           **({"input_id": data["id"]} if role == "user" and data.get("id") else {}),
           "role": role, "text": text}
    return preview(row)


_EARLIER_TOOL_DETAIL_LIMIT = 300


def _desktop_earlier_messages(local, epoch, cursor, before, recipients=SHIPPED_RECIPIENTS):
    """Backfill chat and inspectable work at this cursor. Never replay old controls."""
    from . import desktop_history

    if before <= 1:
        with _local_lock(local):
            local.desktop_messages = None
        return _EarlierMessagesView([])
    key = (local.client.run, epoch, cursor, before)
    with _local_lock(local):
        cached = getattr(local, "desktop_messages", None)
        if cached and cached.matches(local.client, epoch, cursor, before, recipients):
            if cached.key != key:
                local.desktop_messages = cached._replace(key=key)
            return _EarlierMessagesView(
                [row.copy() for row in cached.messages],
                events=cached.events,
                calls=cached.calls,
                notes=cached.notes,
                has_earlier=cached.has_earlier,
            )
    from ..context_checkpoint import saved_checkpoint

    rows = desktop_history.display_rows(local.client, cursor, before)
    has_earlier = rows.has_earlier
    hidden = _desktop_requeued(rows) | _checkpoint_message_seqs(rows)
    given = {row["payload"].get("id") for row in rows if row["kind"] in ("input.admitted", "input.steered")}
    withdrawn = {row["payload"]["id"] for row in rows if row["kind"] == "input.withdrawn" and row["payload"].get("id")}
    tool_items, earlier_calls, earlier_notes = desktop_history.steps(rows, _EARLIER_TOOL_DETAIL_LIMIT, client=local.client)
    messages = []
    sources = desktop_history.comparison_sources(rows, client=local.client)
    for event in rows:
        if event["seq"] in tool_items:
            messages.append(tool_items[event["seq"]])
            continue
        if event["kind"] == "input.received" and event["payload"].get("id") in withdrawn - given:
            continue
        if marker := (saved_checkpoint(event) or run_plan.item(event)
                      or research_comparison.item(event, source=sources.get(event["seq"]))):
            messages.append(marker)
            continue
        if event["kind"] == "agent.message":
            messages.extend(_desktop_handoffs(event, recipients))
            continue
        if event["kind"] in NOTICE_KINDS:
            messages.extend(notice_items(event))
            continue
        if event["kind"] not in ("input.received", "message.completed", *desktop_branch.KINDS) or event["seq"] in hidden:
            continue
        recipient = event["payload"].get("role") or event["actor"]
        message = _desktop_message(local.client, event, recipient, recipients)
        if message:
            messages.append(message)
    desktop_earlier = tuple(
        event for event in rows
        if event["kind"].startswith("input.") or event["kind"] in {"message.completed", "provider.paused"}
    )
    entry = desktop_history.EarlierMessages(
        key, messages, desktop_earlier, earlier_calls, earlier_notes,
        frozenset(recipients), has_earlier, local.client, getattr(local.client, "viewer", None),
        getattr(local.client, "event_connection", None),
    )
    with _local_lock(local):
        local.desktop_messages = entry
    return _EarlierMessagesView(
        [row.copy() for row in messages],
        events=desktop_earlier,
        calls=earlier_calls,
        notes=earlier_notes,
        has_earlier=has_earlier,
    )


def _unanswered(local) -> UnansweredJournal:
    """Core's unanswered question, read once per connection and then only as the journal grows."""
    client = local.client
    with _local_lock(local):
        held = getattr(local, "unanswered", None)
        if held is None or held[0] is not client:
            held = local.unanswered = (client, UnansweredJournal(client))
        return held[1]


def _desktop_manager_target(client, owner, targets, epoch):
    """Single resolved Manager target for both the Pill and Desktop views."""
    from .. import subscriptions
    from ..manager_drafts import account_scope
    from .storage import canonical, digest

    manager = targets.get("manager") or targets.get("side") or {}
    has_agent = any(row["id"] == "manager" and row["group"] == "side"
                    for row in _desktop_agents(client, owner, []))
    provider = manager.get("provider")
    model = manager.get("model")
    effort = manager.get("effort")
    service_tier = manager.get("service_tier")
    tier = subscriptions.tier_label(service_tier, {"tier": "standard"}) if model else None
    try:
        identity = account_scope(client.run)
    except ValueError:
        identity = None
    revision = digest(canonical([
        client.run, epoch, owner.get("profile_revision"), identity,
        {"provider": provider, "model": model, "effort": effort,
         "service_tier": service_tier, "enabled": has_agent},
    ]))
    if not has_agent:
        available, reason = False, "manager_unavailable"
    elif identity is None or not has_account():
        available, reason = False, SignInRequired.code
    elif not provider or not model:
        available, reason = False, "manager_provider_unavailable"
    elif not _verified_target(manager):
        available, reason = False, "manager_model_unverified"
    elif (account := by_provider(provider)) not in (None, SYNTH) and not subscriptions.signed_in(account.key):
        available, reason = False, account.sign_in_required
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
    require_account()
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
    subscriptions.require_signed_in(selected.get("provider"))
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


def _clip_inline(text, limit=92):
    flat = " ".join(str(text).replace("`", "'").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _short_path(path):
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    if len(parts) <= 2:
        return "/".join(parts)
    return "/".join(parts[-2:])


def _strip_cd_prefix(cmd: str) -> str:
    import re

    stripped = re.sub(r"""^cd\s+(?:"[^"]*"|'[^']*'|[^\s;&]+)\s*&&\s*""", "", cmd.strip())
    return stripped or cmd.strip()


def _summarize_synth_js(script: str) -> tuple[str, bool]:
    """Extract a concise human-readable summary from a `synth-js` Code Mode script.

    Returns `(summary, is_shell_cmd)` where `is_shell_cmd` is True when the script is a thin
    `tools.run(['sh', '-c', ...])` wrapper.
    """
    import re

    text = str(script or "").strip()
    if not text:
        return "script", False

    # 1. Thin shell wrapper: tools.run(['sh', '-c', '<cmd>']) or bash -c
    shell_match = re.search(
        r"""tools\.run\(\s*\[\s*['"](?:sh|bash|/bin/sh|/bin/bash)['"]\s*,\s*['"]-c['"]\s*,\s*(['"`])(.*?)\1""",
        text,
        re.DOTALL,
    )
    if shell_match:
        cmd = _strip_cd_prefix(shell_match.group(2))
        # Keep the first clause when chained with separator echos.
        first_clause = re.split(r";\s*echo\s+", cmd, maxsplit=1)[0].strip()
        if first_clause:
            return first_clause, True

    # 2. Inline Python run (e.g. `const py = String.raw`...`; tools.run(['python3', '-c', py, ...])`)
    if re.search(r"""tools\.run\(\s*\[\s*['"][^'"]*python""", text) or "String.raw`" in text:
        # Look for an explicit file path argument in tools.run([...]) or open('...')
        path_match = re.search(
            r"""['"]([^'"]+\.(?:pdf|py|json|md|txt|csv|lean|ndjson|sh|log))['"]""",
            text,
        )
        if "import fitz" in text:
            if path_match:
                return f"python3 (PDF) {_short_path(path_match.group(1))}", False
            return "python3 (PDF search)", False
        if path_match:
            return f"python3 {_short_path(path_match.group(1))}", False
        return "python3 script", False

    # 3. Direct tools.run(['cmd', 'arg1', ...])
    run_match = re.search(r"""tools\.run\(\s*\[([^\]]{1,200})\]""", text)
    if run_match:
        tokens = re.findall(r"""['"]([^'"]+)['"]""", run_match.group(1))
        if tokens:
            cmd0 = _short_path(tokens[0]) if "/" in tokens[0] else tokens[0]
            rest = " ".join(tokens[1:4])
            return (f"{cmd0} {rest}".strip()), True

    # 4. File helper calls: tools.read / tools.write / tools.edit
    file_match = re.search(r"""tools\.(read|write|edit|list)\(\s*['"]([^'"]+)['"]""", text)
    if file_match:
        return f"{file_match.group(1)} {_short_path(file_match.group(2))}", False

    # 5. Fallback: first meaningful line without JS boilerplate
    for line in text.splitlines():
        clean = re.sub(r"^(?:const|let|var)\s+\w+\s*=\s*(?:await\s+)?", "", line.strip())
        if clean:
            return clean, False
    return "script", False


def _tool_call_preview(name, raw_args, fallback_kind="tool"):
    """Format a Codex-style concise single-line preview + full detail tooltip for one tool call."""
    args = {}
    if isinstance(raw_args, dict):
        args = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                args = parsed
        except ValueError:
            pass
    tool = str(name or fallback_kind or "tool").strip().lower()
    if tool in {"command_run", "run_command", "shell", "exec"}:
        argv = args.get("argv") if isinstance(args.get("argv"), list) else None
        if argv and len(argv) >= 2 and str(argv[0]).strip() == "synth-js":
            script = str(argv[1]).strip()
            detail = f"synth-js {script}"[:4000]
            summary, is_shell = _summarize_synth_js(script)
            if is_shell:
                return f"Ran `{_clip_inline(summary, 76)}`", detail
            return f"Ran code · `{_clip_inline(summary, 64)}`", detail
        if argv and len(argv) >= 3 and str(argv[0]).strip() in {"sh", "bash", "/bin/sh", "/bin/bash"} and str(argv[1]).strip() == "-c":
            clean = str(argv[2]).strip()
            if clean:
                return f"Ran `{_clip_inline(_strip_cd_prefix(clean), 88)}`", clean[:4000]
        cmd = args.get("command")
        if isinstance(cmd, str) and cmd.strip().lower() == "null":
            cmd = None
        if not cmd and argv is not None:
            cmd = " ".join(str(a) for a in argv)
        if isinstance(cmd, str) and cmd.strip():
            clean = cmd.strip()
            detail = clean[:4000]
            return f"Ran `{_clip_inline(_strip_cd_prefix(clean), 88)}`", detail
        return "Ran command", None
    if tool == "command_result":
        job = args.get("job")
        if isinstance(job, str) and job:
            short_job = job[:8] if len(job) >= 16 and all(c in "0123456789abcdefABCDEF-" for c in job) else _clip_inline(job, 28)
            return f"Checked output `{short_job}`", job
        return "Checked output", None
    if tool in {"read_file", "file_read", "read", "view_file"}:
        path = args.get("path") or args.get("file") or args.get("target")
        if isinstance(path, str) and path.strip():
            start, end = args.get("start_line") or args.get("offset"), args.get("end_line")
            span = f":L{start}-{end}" if start and end else (f":L{start}" if start else "")
            return f"Read `{_short_path(path)}{span}`", str(path)
        return "Read file", None
    if tool in {"write_file", "create_file", "edit_file", "patch_file", "apply_patch", "replace_file"}:
        verb = "Created" if tool in {"write_file", "create_file"} else "Edited"
        path = args.get("path") or args.get("file") or args.get("target")
        if isinstance(path, str) and path.strip():
            return f"{verb} `{_short_path(path)}`", str(path)
        return f"{verb} file", None
    if tool in {"grep", "search", "ripgrep", "search_files", "grep_search"}:
        pat = args.get("pattern") or args.get("query")
        path = args.get("path") or args.get("dir")
        if isinstance(pat, str) and pat.strip():
            where = f" in `{_short_path(path)}`" if isinstance(path, str) and path.strip() else ""
            return f"Searched `{_clip_inline(pat, 44)}`{where}", f"{pat} ({path})" if path else pat
        return "Searched workspace", None
    if tool in {"list_dir", "list_files", "find_files"}:
        path = args.get("path") or args.get("dir") or "."
        return f"Listed `{_short_path(path)}`", str(path)
    if tool == "read_journal":
        since = args.get("since")
        return (f"Read journal from #{since}" if since is not None else "Read journal"), None
    if tool == "delegate_subagents":
        items = args.get("assignments")
        if isinstance(items, list) and items:
            ids = [str(it.get("id") or "subagent") for it in items if isinstance(it, dict)]
            noun = "subagent" if len(ids) == 1 else "subagents"
            shown = ", ".join(f"`{_clip_inline(i, 24)}`" for i in ids[:4])
            extra = f" +{len(ids) - 4}" if len(ids) > 4 else ""
            detail_lines = [
                f"{it.get('id') or 'Subagent'} · {it.get('goal') or ''}" for it in items if isinstance(it, dict)
            ]
            return f"Delegated {len(ids)} {noun}: {shown}{extra}", "\n".join(detail_lines)[:4000]
        return "Delegated subagents", None
    if tool == "temper_automation":
        action = str(args.get("action") or "").strip().lower()
        aid = args.get("automation_id") or args.get("label")
        defn = args.get("definition") if isinstance(args.get("definition"), dict) else {}
        verbs = {
            "deploy": "Deployed", "validate": "Validated", "revise": "Revised",
            "pause": "Paused", "resume": "Resumed", "remove": "Removed",
            "list": "Listed", "inspect": "Inspected",
        }
        verb = verbs.get(action, "Automation")
        if action == "list":
            return "Listed automations", None
        target = f"`{_clip_inline(str(aid), 36)}`" if isinstance(aid, str) and aid else "automation"
        extra = ""
        if defn.get("type") == "dag" and isinstance(defn.get("steps"), list):
            count = len(defn["steps"])
            extra = " (1 step)" if count == 1 else f" ({count} steps)"
        detail = json.dumps(args, indent=2)[:4000] if args else None
        return f"{verb} {target}{extra}", detail
    if tool == "set_workflow_status":
        st = args.get("status") if isinstance(args.get("status"), dict) else args
        state = st.get("state") if isinstance(st, dict) else None
        text = st.get("text") if isinstance(st, dict) else None
        if isinstance(text, str) and text.strip():
            prefix = f"Status `{state}`: " if isinstance(state, str) and state else "Status: "
            return f"{prefix}{_clip_inline(text, 64)}", text[:4000]
        return "Updated workflow status", None
    if tool == "queue_to":
        role = args.get("role") or args.get("to")
        msg = args.get("message") or args.get("request") or ""
        if isinstance(role, str) and role:
            snippet = f": {_clip_inline(str(msg), 56)}" if isinstance(msg, str) and msg.strip() else ""
            return f"Messaged `{role}`{snippet}", str(msg)[:4000] or None
        return "Messaged agent", None
    if tool in {"monitor_create", "monitor_update", "monitor_delete", "monitor_list"}:
        verb = {"monitor_create": "Created monitor", "monitor_update": "Updated monitor",
                "monitor_delete": "Removed monitor", "monitor_list": "Listed monitors"}[tool]
        mid = args.get("monitor_id") or args.get("id")
        return (f"{verb} `{_clip_inline(str(mid), 32)}`" if isinstance(mid, str) and mid else verb), None
    if tool == "hillclimb_launch":
        algo = args.get("algorithm") or "hillclimb"
        req = args.get("request") or ""
        return f"Launched `{algo}`{f' `{_clip_inline(str(req), 32)}`' if req else ''}", json.dumps(args)[:4000]
    if tool == "expand_subagent_capacity":
        mc = args.get("max_concurrent")
        mpr = args.get("max_per_run")
        explanation = args.get("reason")
        cap = f"{mc} concurrent" if isinstance(mc, int) else "subagents"
        if isinstance(mpr, int):
            cap = f"{cap} · {mpr} per run"
        detail = cap
        if isinstance(explanation, str) and explanation.strip():
            detail = f"{cap}\n{explanation.strip()}"[:4000]
        return f"Requested capacity `{cap}`", detail
    for key in ("path", "file", "command", "query", "pattern", "url", "notebook", "title", "job", "id"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            label = tool.replace("_", " ").capitalize()
            return f"{label} `{_clip_inline(val, 72)}`", val[:4000]
    return str(fallback_kind or tool).replace("_", " ").capitalize(), None


def _parse_iso_ts(raw):
    if not isinstance(raw, str) or not raw:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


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
    from . import desktop_history, pairing
    from .manager_sessions import MANAGER_PREFIX
    from .state import Session

    client = local.client
    if client.viewer is not None or client.run.startswith(MANAGER_PREFIX):
        raise ValueError("desktop_owner_required")
    local_only = {"desktop-comparison-pairs", "desktop-command-preview", "desktop-attachment"}
    if action not in local_only and not getattr(local, "on_device_autostart_checked", False):
        local.on_device_autostart_checked = True
        from .. import on_device

        on_device.ensure_engine_started()
    # The app asks this while a view runs on its screen. The owner's view is the whole conversation and the views need
    # nothing of it, so this read alone goes without. Runtime, session and binding are checked as for every action.
    only_views = action == "desktop-inline" and set(args) == {"epoch"}
    if only_views:
        pairing.verify_runtime(local)
    owner = {} if only_views else pairing.attach(local)
    session = Session(local)
    head, _ = session.snapshot()
    if (head.epoch != args.get("epoch") or client.companion("status").get("status") != "unbound"
            or not (only_views or owner.get("profile"))):
        raise ValueError("desktop_session_changed")
    if action == "desktop-attachment":
        return local.desktop_attachments.stage(client.run, args)
    if action == "desktop-draft":
        from ..manager_drafts import account_scope, add_spoken, exchange, take_accepted

        if set(args) in ({"epoch", "capture", "text"}, {"epoch", "capture", "text", "target_revision"}):
            scope = account_scope(client.run)
            if scope or "target_revision" in args:
                view = client.send("snapshot")
                targets = {entry["role"]: entry for entry in view["model_targets"]}
                target = _desktop_manager_target(client, owner, targets, head.epoch)
                if view.get("run") != client.run or args.get("target_revision") != target["revision"]:
                    raise ValueError("manager_target_changed")
            take_accepted(client)
            return add_spoken(client.state, client.run, capture=args["capture"], text=args["text"], scope=scope)
        if set(args) not in ({"epoch"}, {"epoch", "revision", "text"}):
            raise ValueError("invalid_arguments")
        if "text" not in args:
            take_accepted(client)
        return exchange(client.state, client.run, revision=args.get("revision", ""), text=args.get("text"))
    if action == "desktop-fork":
        return desktop_branch.fork(local, args)
    if action in {"desktop-move-preview", "desktop-move"}:
        from . import desktop_move

        return desktop_move.move(local, args, preview=action == "desktop-move-preview")
    if action == "desktop-command-preview":
        return desktop_history.command_preview(client, args)


    if action == "desktop-comparison-pairs":
        from ..research_comparison import read_pairs

        return read_pairs(client, args)
    if action == "desktop-set-goal":
        if (set(args) != {"epoch", "goal", "revision"} or not isinstance(args["goal"], str)
                or type(args["revision"]) is not int or args["revision"] < 0):
            raise ValueError("invalid_arguments")
        return client.send("set_goal", expected_revision=args["revision"], goal=args["goal"])
    if action == "desktop-export-markdown":
        from .desktop_export import export_part

        return export_part(client, args, workspace=str(local.workspace), recipients=thread_recipients(owner))
    research = {}
    if "research_sample" in args and (action != "desktop-send" or "research_revision" not in args):
        raise ValueError("invalid_arguments")
    if action == "desktop-send" and "research_revision" in args:
        revision = args["research_revision"]
        text = args.get("text")
        if (set(args) - {"research_sample"} != {"epoch", "operation", "text", "research_revision"}
                or type(revision) is not int or not 0 <= revision < 2**63
                or not isinstance(text, str) or not text.strip() or len(text) > 512
                or len(text.splitlines()) != 1 or not text.isprintable()):
            raise ValueError("invalid_run_goal")
        research["research_revision"] = revision
        if "research_sample" in args:
            research["research_sample"] = research_comparison.sample_reference(args["research_sample"])
        args = {k: v for k, v in args.items() if k not in research}
    if action in _AGENT_WORK:
        require_account()
        # Only Core moves with its message. The Manager's target was checked before the person sent.
        if action == "desktop-send" and use_connected_account(client, owner):
            owner = pairing.attach(local)
    if action in {"desktop-queue-withdraw", "desktop-queue-steer"}:
        return queue_action(client, action, args)
    if action == "desktop-playbook":
        return _desktop_playbook(client, owner, args)
    if action == "desktop-folder" and set(args) <= {"epoch", "path"}:
        # PATH is the person's answer to the app's own question; without one the folder is taken back.
        from .. import extra_folder

        given = "path" in args
        return {"status": extra_folder.add(client, str(args["path"])) if given else extra_folder.remove(client)}
    if action == "desktop-off-limits" and set(args) == {"epoch", "words"}:
        # The app asked the person before it sent a removal.
        from .. import off_limits_edit

        return {"status": off_limits_edit.command(str(args["words"]), local.workspace).replace("\n", " · ")}
    if action == "desktop-memory":
        from .desktop_memory import desktop_memory

        return desktop_memory(client, args)
    if action == "desktop-decision-all":
        return _desktop_batch(local, owner, args)
    if action == "desktop-inline":
        from .desktop_inline import show

        return show(client, args)
    if action == "desktop-result":
        from .desktop_results import act

        return act(client, args)
    if action == "desktop-options" and args.get("field") == "model":
        from .picker_bridge import refresh_core_models

        refresh_core_models(client, owner["profile"])
    model_view = client.send("snapshot", **({"at": owner["cursor"]} if action in _AT_CURSOR else {}))
    bound_history = _desktop_bound_history(model_view, client.run, owner["cursor"])
    reservations = (
        bound_history["active_turns"]
        if bound_history is not None and isinstance(bound_history.get("active_turns"), list)
        else None
    )
    targets = {entry["role"]: entry for entry in model_view["model_targets"]}
    manager_target = _desktop_manager_target(client, owner, targets, head.epoch)
    enabled = manager_target["available"]
    if action == "desktop-slash":
        return _desktop_slash(local, owner, targets, args)
    if action in {"desktop-options", "desktop-setting"}:
        if args.get("field") == "agents":
            return _agent_options(local, owner, targets, action, args)
        return _desktop_picker(local, owner, targets.get("core"), action, args)
    if action == "desktop-decision":
        coordinator = _ensure_approval_coordinator(local)
        return _desktop_approval(client, owner, args, coordinator=coordinator,
                                 closed=_closed_approvals(local), superseded=_superseded_approvals(local),
                                 revoked=_revoked_approvals(local), installs=getattr(local, "pack_installs", None))
    if action == "desktop-model-access":
        # The app shows the question, and sends back `shown` when the person says yes to exactly that one.
        if set(args) not in ({"epoch"}, {"epoch", "allow"}, {"epoch", "remove"}) or args.get("remove", True) is not True:
            raise ValueError("invalid_arguments")
        return model_access.for_app(local.workspace, model_access.routes_of(targets.values()), args.get("allow"),
                                    take_back="remove" in args)
    if action == "desktop-sites":
        if set(args) - {"allow", "words"} != {"epoch"} or "allow" in args and not args.get("words"):
            raise ValueError("invalid_arguments")
        return egress_sites_edit.for_app(str(args.get("words", "")), local.workspace, args.get("allow"))
    if action == "desktop-security":
        # As above: a change that lets more in is a question first, and `allow` answers exactly that one.
        if set(args) - {"allow", "words"} != {"epoch"} or "allow" in args and not args.get("words"):
            raise ValueError("invalid_arguments")
        return security_command.for_app(args.get("words", ""), local.workspace,
                                        model_access.routes_of(targets.values()), args.get("allow"))
    if action == "desktop-box":
        # As above: starting a box, downloading its image and copying its changes are questions first.
        if set(args) - {"allow", "words"} != {"epoch"} or "allow" in args and not args.get("words"):
            raise ValueError("invalid_arguments")
        try:
            return box_command.for_app(str(args.get("words", "")), client, args.get("allow"))
        except box_command.BoxRefused as refused:
            return {"text": str(refused)}  # a sentence with its cause; the app shows other errors by their code
    if action == "desktop-auto-approve":
        # As above: turning it on, or another reviewer, is a question first.
        if set(args) - {"allow", "words"} != {"epoch"} or "allow" in args and not args.get("words"):
            raise ValueError("invalid_arguments")
        return auto_approve_command.for_app(str(args.get("words", "")), local.workspace, args.get("allow"), client.send)
    if action == "desktop-leak":
        # As above, for every project at once.
        if set(args) - {"allow", "words"} != {"epoch"} or "allow" in args and not args.get("words"):
            raise ValueError("invalid_arguments")
        return leak_command.for_app(args.get("words", ""), args.get("allow"))
    if action in {"desktop-send", "desktop-manager", "desktop-agent-send"} and "turn" not in args:
        asked_of = {"desktop-send": "core", "desktop-manager": "manager"}.get(action) or args.get("role")
        from .. import lab_session

        lab_session.before_sending(local.workspace, owner, model_access.routes_of([targets.get(asked_of) or targets.get("side") or {}]))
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
        attachment = action == "desktop-send" and "attachment_sha256" in args
        expected = {"text", "epoch", "operation"}
        if attachment:
            expected.add("attachment_sha256")
        if (set(args) != expected or not isinstance(text, str)
                or not isinstance(operation, str) or len(operation) != 32
                or any(c not in "0123456789abcdef" for c in operation)
                or "\0" in text or len(text.encode()) > DESKTOP_MESSAGE_BYTES_MAX):
            raise ValueError("invalid_desktop_message")
        if attachment:
            text += local.desktop_attachments.consume(client.run, head.epoch, operation, args["attachment_sha256"])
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
                receipt = submit_core_turn(client, text, operation, parts=parts, **research)
            except Rejected as error:
                if isinstance(error.refusal, dict) and error.refusal.get("failed_check") == "current_measured_sample":
                    raise ValueError("selected_sample_unavailable") from error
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
        if args["operation"] == "box_workflow":
            from .desktop_box_workflows import box_workflow_action

            box_workflow_action(
                client, local.workspace, "desktop-box-workflow-stop",
                {"epoch": args["epoch"], "workflow": args["job"]},
            )
            return {"status": "", "state": "stopped", "job": args["job"]}
        from .desktop_jobs import stop_desktop_local_job

        return stop_desktop_local_job(client, local.workspace, args["job"], args["operation"])
    if action == "desktop-cancel" and set(args) == {"epoch", "turn"}:
        _desktop_control(client, owner, args["turn"])
        return {"status": "Stopping…"}
    if action == "desktop-compact" and {"queued_seq", "context_seq", "turn"}.intersection(args):
        return compact_queued_effort(client, owner, targets.get("core", {}), args)
    if action == "desktop-compact" and set(args) == {"epoch", "operation"}:
        from ..slash import compact

        return {"status": compact(client, args["operation"])}
    if action in _SWARMS:
        from .desktop_swarms import swarm_action

        return swarm_action(client, local.workspace, action, args)
    if action in {"desktop-box-workflow-detail", "desktop-box-workflow-stop", "desktop-box-workflow-changes"}:
        from .desktop_box_workflows import box_workflow_action

        return box_workflow_action(client, local.workspace, action, args)
    if action in {
        "desktop-thread-links",
        "desktop-thread-link-grant",
        "desktop-thread-link-revoke",
        "desktop-thread-send",
        "desktop-thread-inbox",
    }:
        from .desktop_thread_links import thread_link_action

        return thread_link_action(client, local.workspace, action, args)
    if action == "desktop-grants":
        from .. import notebook_grants

        return notebook_grants.list_grants(local.workspace)
    if action == "desktop-grant-folder":
        from .. import notebook_grants

        path_arg = str(args.get("path") or "").strip()
        if not path_arg:
            raise ValueError("path_required")
        writable = bool(args.get("writable", False))
        alias_arg = str(args.get("alias")).strip() if args.get("alias") else None
        res = notebook_grants.grant_folder(local.workspace, path_arg, alias=alias_arg, writable=writable)
        return {**res, "workspace_grants": notebook_grants.list_grants(local.workspace)}
    if action == "desktop-grant-mode":
        from .. import notebook_grants

        alias_arg = str(args.get("alias") or "").strip()
        if not alias_arg:
            raise ValueError("alias_required")
        res = notebook_grants.set_grant_mode(local.workspace, alias_arg, writable=bool(args.get("writable", False)))
        return {**res, "workspace_grants": notebook_grants.list_grants(local.workspace)}
    if action == "desktop-grant-revoke":
        from .. import notebook_grants

        alias_arg = str(args.get("alias") or "").strip()
        if not alias_arg:
            raise ValueError("alias_required")
        res = notebook_grants.revoke_grant(local.workspace, alias_arg)
        return {**res, "workspace_grants": notebook_grants.list_grants(local.workspace)}
    if action == "desktop-wake-now":
        from ..side_panel import profile_side_agents

        role = args.get("role")
        if role in (None, "core"):
            return wake_now(client, args)
        side_roles = {row["id"] for row in _desktop_agents(client, owner, []) if row["group"] == "side"}
        runtime_roles = {key: name for name, key in profile_side_agents(owner.get("profile") or {}).items()}
        return wake_now(client, args, allowed_roles=side_roles, runtime_roles=runtime_roles)
    if action != "desktop-thread" or set(args) != {"epoch"}:
        raise ValueError("invalid_desktop_action")
    cursor = owner["cursor"]
    window_start = desktop_history.live_start(cursor)
    recipients = thread_recipients(owner)
    earlier_view = _desktop_earlier_messages(local, head.epoch, cursor, window_start + 1, recipients)
    items = list(earlier_view)
    earlier_events = getattr(earlier_view, "events", ())
    earlier_calls = getattr(earlier_view, "calls", {})
    earlier_notes = getattr(earlier_view, "notes", set())
    earlier_has_more = getattr(earlier_view, "has_earlier", False)
    from ..approvals import DeniedFilePreviews, decision
    from ..context_checkpoint import CHECKPOINT_LABEL, CheckpointSizes, checkpoint_text, saved_checkpoint
    from ..job_tray import TERMINAL, job_notice
    from ..owner_activity import OwnerActivityProjection
    from ..plugin_read_status import PluginReadStatus
    from ..renderer_events import EventKind
    from ..turn_speed import TurnSpeeds
    from .automation_rpc import automation_thread_payload
    from .desktop_boxes import with_cards
    from .desktop_effects import EffectLabels, decision_row
    from .desktop_inline import attach_views
    from .desktop_panels import PanelItems
    from .desktop_results import attach_results
    from .desktop_steps import WORKING, group_steps, live_rows, response_wait, show_slot_waits
    from .desktop_tools import CallState, ToolRows

    installs = getattr(local, "pack_installs", None)
    plugin_reads = PluginReadStatus()
    effect_labels = EffectLabels()
    denied_file_previews = DeniedFilePreviews()
    owner_activity = OwnerActivityProjection()
    activity_items = {}
    tool_items, tool_targets, tool_rows, panel_items = {}, {}, ToolRows(), PanelItems(items)
    speeds, step_notes, checkpoints, checkpoint_rows = TurnSpeeds(), set(), CheckpointSizes(), []
    events, turns, effect_targets, turn_models = [], {}, {}, {}
    raw_page_events = desktop_history.live_events(local, head.epoch, cursor, recipients)
    # Always backfill the active Core turn's recent steps/tools so they never vanish behind glyph noise.
    early_active = _desktop_active(reservations if reservations is not None else raw_page_events, recipients)
    active_core_turn_id = next((tid for tid, role in early_active.items() if role == "core"), None)
    active_backfill = []
    if active_core_turn_id and not any(
        e["kind"] == "turn.reserved" and e.get("turn") == active_core_turn_id for e in raw_page_events
    ):
        page_first_seq = raw_page_events[0]["seq"] if raw_page_events else cursor + 1
        active_backfill = _read_active_turn_steps(client, active_core_turn_id, page_first_seq, limit=120)
        if active_backfill:
            seen_seqs = {e["seq"] for e in raw_page_events}
            raw_page_events = [e for e in active_backfill if e["seq"] not in seen_seqs] + raw_page_events
    if active_backfill:
        window_seqs = {e["seq"] for e in raw_page_events if e.get("seq") is not None}
        if window_seqs:
            items = [row for row in items if row.get("seq") not in window_seqs]
    sources = desktop_history.comparison_sources(raw_page_events, client=client)
    for event in raw_page_events:
        events.append(event)
        kind, data = event["kind"], event["payload"]
        tool_rows.observe(event)
        speeds.observe(event)
        checkpoints.observe(event)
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
        if marker := saved_checkpoint(event):
            items.append(marker)
            continue
        if comparison := research_comparison.item(event, source=sources.get(event["seq"])):
            items.append(comparison)
            continue
        if plan := run_plan.item(event):
            items.append(plan)
            if kind in run_plan.KINDS:
                continue
        if kind == "agent.ui.changed":
            panel_items.observe(event, core=recipient == "core")
            continue
        if kind in ("input.received", "message.completed", *desktop_branch.KINDS):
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
        elif kind == EventKind.CHECKPOINT_WRITTEN:
            role, text = "activity", CHECKPOINT_LABEL
            checkpoint_rows.append(event["seq"])
        elif kind == EventKind.WAKE_FIRED and (woke := woke_words(data)) is not None:
            role, text = "activity", woke
        elif kind == "tool.started":
            tool_rows.record_start(event)
            role, text = "activity", ""  # Render once after settlement, including late exits.
            tool_targets[(event.get("turn"), data.get("tool_id"))] = data.get("target")
        elif kind == "tool.finished" and isinstance(data.get("replaced_by"), str) and data["replaced_by"]:
            # A newer proposal replaced this call's proposal: nobody denied it (runtime c66d76bd1).
            key = (event.get("turn"), data.get("tool_id"))
            if key in tool_items:
                tool_rows.superseded(*key, data.get("path"))
                continue
            text = _replaced_tool_row(tool_targets.get(key), data.get("path"))
            role = "activity"
        elif kind == "tool.finished":
            started = tool_items.get((event.get("turn"), data.get("tool_id")))
            if started is not None:
                tool_rows.record_finish(event)
            continue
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
                    "turn.reserved": WORKING, "file.changed": "Edited a file",
                    "input.not_delivered": "Message not delivered", "input.withdrawn": "Message withdrawn",
                    "input.quarantined": "Message delivery not confirmed",
                    "turn.finished": _desktop_turn_status(outcome, data.get("fault"), revoked)}[kind]
            if kind == "turn.finished" and outcome == "failed" and isinstance(data.get("fault"), dict):
                from ..turn_failure import turn_failure_detail, turn_failure_meta

                turn_id = event.get("turn")
                turn_model = turn_models.get(turn_id)
                turn_provider = data["fault"].get("service") or targets.get(recipient, {}).get("provider")
                item_detail = turn_failure_detail(data["fault"], model=turn_model, provider=turn_provider)
                fault_meta = turn_failure_meta(data["fault"], model=turn_model, provider=turn_provider)
            else:
                fault_meta = None
        else:
            continue
        if recipient not in recipients:
            continue
        turn_end = None
        if kind in {"turn.finished", "input.not_delivered"}:
            ended = data.get("outcome", {})
            outcome = ended.get("kind") if isinstance(ended, dict) else ended
            turn_end = _desktop_turn_end(kind, outcome, data.get("fault"))
        item = {"seq": event["seq"], "turn": event.get("turn"), "recipient": recipient,
                "role": role, "text": text[:8000] + ("…" if len(text) > 8000 else "")}
        if turn_end is not None:
            item["turn_end"] = turn_end
        if item_detail:
            item["detail"] = item_detail
        if kind == "turn.finished" and fault_meta:
            item["fault_meta"] = fault_meta
        if activity is not None:
            activity_items[activity.sequence] = item
        if kind == "tool.started":
            tool_items[(event.get("turn"), data.get("tool_id"))] = item
        if kind == EventKind.CHECKPOINT_WRITTEN:
            # A step that ended, whose text opens like what a call printed.
            item.update(call=CallState.ENDED.value, output=checkpoint_text(data))
        if verdict or kind in {"approval.requested", "file.changed", EventKind.CHECKPOINT_WRITTEN}:
            step_notes.add(event["seq"])
        items.append(item)
    if active_backfill:
        items.sort(key=lambda r: (r.get("seq") is None, r.get("seq") or 0))
    for item in items:
        if item["seq"] in checkpoint_rows:
            item["text"] = checkpoints.label(item["seq"])
    tool_calls = tool_rows.settled(client)
    for key, item in tool_items.items():
        item.update(tool_calls[key].row().to_wire())
    opening = _desktop_opening(local, head.epoch, events, recipients)
    roster_events = _desktop_roster_events(local, head.epoch, owner, events)
    if session.snapshot()[0].epoch != head.epoch:
        raise ValueError("desktop_history_changed")
    active = _desktop_active(reservations if reservations is not None else events, recipients)
    owner_steering, steering = _desktop_steering(
        events, active, reservations, model_view.get("steering") if bound_history is not None else None,
    )
    hidden = _desktop_requeued(events) | _checkpoint_message_seqs(events)
    current_plan = run_plan.desktop_current(local, head.epoch, cursor, window_start, events)
    items = run_plan.coalesce([row for row in items if row["seq"] not in hidden])
    from .desktop_thread_links import thread_link_frame

    links, items = thread_link_frame(client, local.workspace, items)
    journal = (*earlier_events, *events)
    queue = OwnerQueue(journal)
    items, queued_messages = split_queue(items, queue)
    mark_paused(items, {event["turn"]: event["seq"] for event in events
                        if event["kind"] == "turn.finished" and event.get("turn")}, queue.put_back)
    queued = {_desktop_role(role): count for role, count in queue.counts().items()}
    # A message that no pause holds starts at once, or after the turn that runs.
    pauses = owner.get("provider_pauses") or ()
    stopped = held_back(recipients, targets, pauses)
    waiting = {role: count for role, count in queued.items() if role in stopped}
    held = {role for target in queue.holding() if (role := _desktop_role(target)) in recipients}
    live = _desktop_live(local, cursor, active, journal)
    began = {row["turn"]: row["seq"] for row in items if row["role"] == "activity" and row["text"] == WORKING}
    # A pause of the provider holds what waits, so nothing starts.
    starting = {_desktop_role(role) for role in queue.starting()} - stopped
    now = live_rows(active, starting, recipients, ((turn, call) for (turn, _), call in tool_calls.items()), began, cursor)
    # What runs now is in the live row, so it has no row among the finished steps.
    in_live_row = {row["turn"] for row in now}
    items = [row for row in items if not (row["role"] == "activity" and (
        row["text"] == WORKING or row.get("call") == CallState.RUNNING and row["turn"] in in_live_row))]
    turn = core_turn(active)
    activity = read_live_activity(client.state, client.run, turn)
    thinking = read_live_thinking(client.state, turn) if activity is None else None
    with _local_lock(local):
        waits = dict(getattr(local, "desktop_admission", {}))
        if activity or thinking:
            waits.pop(turn, None)
            admission = getattr(local, "desktop_admission", None)
            if isinstance(admission, dict):
                admission.pop(turn, None)
    show_slot_waits(waits, live=now)
    if activity is None and thinking is None:
        activity = response_wait(speeds, turn, now)
    for row in now:
        if thinking is not None and row["recipient"] == "core":
            row["thought"] = thinking
    items.extend(live)
    # A successful plan update already has a row. Keep failed attempts inspectable.
    reported = {row.get("turn") for row in items if row.get("plan")}
    covered = {item["seq"] for key, item in tool_items.items()
               if key[0] in reported and item.get("call") == CallState.ENDED
               and tool_targets.get(key) in ("update_plan", "synth_agents/update_plan")}
    items = _enforce_temporal_order([row for row in items if row.get("seq") not in covered])
    items.extend(now)
    attach_views(client, items, tool_items, now)
    attach_results(client, items, tool_items, now)
    items.extend(waiting_rows(waiting, set(active.values())))
    _name_reply_models(items, turn_models, targets.get("core", {}).get("model", ""))
    add_briefs((row for row in items if row["role"] == "agent"), "text")
    bounded, size = [], 0
    for item in reversed(items):
        size += sum(len(item.get(part, "").encode()) for part in ("text", "whole", "detail", "output"))
        size += sum(len(line.encode()) for line in item.get("changed", ()))
        for field in ("plan", "comparison"):
            if field in item:
                size += len(json.dumps(item[field]).encode())
        if size > 120000:
            break
        bounded.append(item)
    steps = dict(earlier_calls)
    steps.update({tool_items[key]["seq"]: call for key, call in tool_calls.items() if key in tool_items})
    step_notes.update(earlier_notes)
    has_earlier = len(bounded) != len(items) or earlier_has_more
    earlier = []
    if has_earlier:
        earlier = desktop_history.earlier_results(local, head.epoch, cursor, raw_page_events, bounded)
    else:
        with _local_lock(local):
            local.desktop_measurements = None
    items = group_steps(bounded[::-1], steps, step_notes, speeds, active)
    if getattr(client, "viewer", None) is None:
        research_comparison.bind_answers(items, journal, client.run)
    automations = automation_thread_payload(local)
    items = with_cards(items, events, automations.get("automations_projection"))
    from .. import extra_folder
    from ..account_usage import last_turn_price
    from .approvals_off import approvals_off
    from .desktop_jobs import desktop_local_jobs, desktop_pack_runs
    from .picker_bridge import desktop_thread_picker_payload, settings_revision
    from .thread_states import last_finish

    delegation = {}
    progress = agent_progress(local, head.epoch, owner, events, reservations or ())
    agents = _desktop_agents(client, owner, roster_events, targets, delegation, progress) + _desktop_swarms(events)
    show_slot_waits(waits, agents=agents)
    if SWARMS_OFFERED:
        from .desktop_swarms import swarm_rows

        agents += swarm_rows(client, local.workspace)
    from .desktop_box_workflows import box_workflow_rows

    box_workflows = box_workflow_rows(client, local.workspace, events)
    agents += box_workflows
    held_threads = held_by(held, targets, pauses)
    name_holds(agents, held_threads)
    _last_replies(agents, items)
    add_briefs(agents, "result")
    box_local_jobs = [
        {
            "id": row["id"],
            "operation": "box_workflow",
            "title": row["name"],
            "state": row["state"],
            "can_stop": client.viewer is None and bool(row.get("running")),
            **({"elapsed_ms": int(row["elapsed_s"] * 1000)} if isinstance(row.get("elapsed_s"), (int, float)) else {}),
        }
        for row in box_workflows
        if row.get("running")
    ]
    local_jobs = desktop_local_jobs(client, local.workspace) + desktop_pack_runs(client, events) + box_local_jobs
    unanswered = _unanswered(local).current(cursor, events)
    if not active and owner.get("profile_revision"):
        if getattr(local, "pending_manual", False):
            from .. import slash
            try:
                slash.permissions(client, owner["profile"], owner["profile_revision"], "manual")
                local.pending_manual = False
            except (RuntimeError, ValueError, OSError) as err:
                logging.getLogger(__name__).debug("deferred manual retry: %s", err)
        elif getattr(local, "pending_yolo", False):
            from .. import slash
            try:
                slash.permissions(client, owner["profile"], owner["profile_revision"], "yolo")
                local.pending_yolo = False
            except (RuntimeError, ValueError, OSError) as err:
                logging.getLogger(__name__).debug("deferred yolo retry: %s", err)
    core_target_row = targets.get("core") or {}
    core_prov_now = core_target_row.get("provider") or owner["profile"].get("core")
    core_model_now = core_target_row.get("model") or ""
    core_effort_now = core_target_row.get("effort")
    prefs_sig = (client.run, core_prov_now, core_model_now, core_effort_now)
    previous = getattr(local, "last_saved_prefs_sig", None)
    if previous != prefs_sig and core_model_now:
        try:
            from .session_save_state import remember_thread_prefs
            remember_thread_prefs(
                local.workspace, client.run,
                model=core_model_now or None,
                provider=core_prov_now or None,
                effort=core_effort_now if isinstance(core_effort_now, str) else None,
                # Opening an older thread must not change what a fresh thread will use.
                update_workspace=previous is not None and previous[0] == client.run,
            )
            local.last_saved_prefs_sig = prefs_sig
        except (AttributeError, RuntimeError, ValueError, TypeError, OSError, KeyError) as err:
            logging.getLogger(__name__).debug("remember_thread_prefs skipped: %s", err)
    if (
        getattr(local, "auto_allow", False)
        and owner.get("pending_effects")
        and _drain_auto_allow_approvals(local, client, owner)
    ):
        owner = client.send("owner_view")
    finish = last_finish(events)
    return {"cursor": cursor, "finished": None if finish is None else finish.to_wire(), "opening": opening, "model_settings": _desktop_model_settings(
                targets, _answering_models(reservations if reservations is not None else events, active)),
            "core_provider": core_prov_now, "stream_activity": activity,
            "manager_last_usage": _manager_last_usage(events),
            "last_price": last_turn_price(events, "core"),
            "manager_last_price": last_turn_price(events, "manager"),
            "last_usage": _core_last_usage(owner),
            "side_models": {role: target.get("model", "") for role, target in targets.items()},
            "agents": agents, "agents_reading": totals_partial(local), "local_jobs": local_jobs, **delegation,
            **automations,
            **desktop_thread_picker_payload(local, owner, targets, head.epoch),
            **({"has_earlier": True} if has_earlier else {}),
            **({"earlier_results": earlier} if earlier else {}),
            "items": items, "run_plan": current_plan.plan, "run_plan_revision": current_plan.revision,
            "model": targets.get("core", {}).get("model", ""),
            "active": active, "active_since": _desktop_active_since(reservations if reservations is not None else events, active),
            "owner_steering": owner_steering, "steering": steering,
            "queued": queued.get("core", 0), "waiting": waiting, "queued_messages": queued_messages,
            "queued_changes": queued_changes(targets.get("core", {}), running_model(active, turn_models)),
            "compaction": context_meter(owner, core_target_row, checkpoints=checkpoints),
            **desktop_timers(client.state, client.run),
            "workspace_grants": _read_workspace_grants(local.workspace),
            "unanswered": None if unanswered is None else unanswered.question,
            "resume": resumable(held, targets, pauses), "held": held_threads,
            "approval": _desktop_approval(
                client, owner, None, None, _closed_approvals(local), _superseded_approvals(local, events),
                _revoked_approvals(local, events)),
            "manager_enabled": enabled, "manager_target": manager_target,
            "permissions": owner["profile"].get("permissions", "manual"),
            "approvals_off": approvals_off(owner, settings_revision(client.run, head.epoch, owner, targets.get("core"))),
            "standing_approvals": _standing_rows(owner),
            "extra_folder": extra_folder.shown(owner), "agent_box": agent_box.shown(owner),
            "box_workflows": box_workflows,
            "thread_links": links}


def _dispatch_app_action(local, action, arguments):
    from ..auth_session.service import AuthSessionService
    from ..plugins_ui.rpc import PLUGINS_RPC_ACTIONS, dispatch_plugins_rpc
    from .automation_rpc import (
        AUTOMATION_RPC_ACTIONS,
        STREAM_RPC_ACTIONS,
        dispatch_automation_rpc,
        dispatch_stream_rpc,
    )
    from .portals_bridge import PORTALS_RPC_ACTIONS, dispatch_portals_rpc

    is_offline = bool(getattr(local, "offline", False)) or _env_offline()
    strict_offline = bool(getattr(local, "strict_offline", False)) or _env_offline()
    if is_offline and action in _OFFLINE_REFUSED_ACTIONS:
        raise ValueError("offline")
    if action == "auth-session":
        from ..auth_session.pipe import dispatch_companion_auth_session

        if getattr(local, "auth_session_service", None) is None:
            local.auth_session_service = AuthSessionService(offline=strict_offline)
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
    if action == "desktop-opening-snapshot":
        # Read the normal floating snapshot with all its owner and session checks. Only
        # the separate panel projection can wait until the conversation is on screen.
        if local.client.viewer is not None:
            raise ValueError("desktop_owner_required")
        if arguments:
            raise ValueError("invalid_arguments")
        result = execute(local, "snapshot", {"surface": "floating"})
        if result.get("epoch") and result["binding"].get("status") == "unbound" and not result.get("views"):
            result["panel_state"] = "deferred"
        else:
            _floating_panels(local.client, result)
        return result
    if action == "desktop-resume":
        # Explicit local owner action only. Snapshot polling and attachment stay passive.
        if arguments:
            raise ValueError("invalid_arguments")
        _reopen_saved_thread(local)
        result = {"resumed": True}
    elif action == "desktop-thread-states":
        from .thread_states import thread_states

        if local.client.viewer is not None:
            raise ValueError("desktop_owner_required")
        return thread_states(arguments)
    elif action == "desktop-recorded-threads":
        from .recorded_threads import recorded_threads

        if local.client.viewer is not None:
            raise ValueError("desktop_owner_required")
        return recorded_threads(arguments)
    elif action == "desktop-offers":
        from .composer_offers import composer_offers

        if local.client.viewer is not None:
            raise ValueError("desktop_owner_required")
        return composer_offers(local, arguments)
    elif action == "desktop-new-thread-model":
        from .new_thread_model import new_thread_model

        if local.client.viewer is not None:
            raise ValueError("desktop_owner_required")
        return new_thread_model(arguments, local.workspace, local.client.state)
    elif action == "desktop-key-account":
        from . import key_accounts

        return key_accounts.act(local.client, arguments)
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
        auth_service = getattr(local, "auth_session_service", None)
        if auth_service is not None and callable(getattr(auth_service, "cancel_all", None)):
            try:
                auth_service.cancel_all()
            except Exception as err:  # noqa: BLE001 - best-effort cancellation during pipe shutdown
                logging.getLogger(__name__).debug("auth_session_service.cancel_all skipped: %s", err)
        with _local_lock(local):
            sub = getattr(local, "desktop_subscription", None)
            if sub is not None:
                local.desktop_subscription = None
        if sub is not None and callable(getattr(sub, "close", None)):
            try:
                sub.close()
            except Exception as err:  # noqa: BLE001 - best-effort subscription close during pipe shutdown
                logging.getLogger(__name__).debug("desktop_subscription.close skipped: %s", err)


def _serve_app(local, reader, writer):
    """Negotiates `push.v1` at startup or keeps legacy request/response."""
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

    _ensure_approval_coordinator(local)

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
