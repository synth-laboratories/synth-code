"""Side-agent and subagent facts of the Mac thread: alerts, running turns, progress and message targets.

The words come from `agent_labels` and the facts from `agent_progress`, the same two modules the
terminal panels use, so the Mac app shows what F2 and F3 show.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from ..agent_labels import INCIDENT_LABELS, Cause, Recovery, agent_name, elapsed_label
from ..agent_messages import MESSAGE_LABELS
from ..agent_progress import AgentProgress
from ..agent_stall import STALLED, Stall
from ..agent_totals import AgentTotals
from ..history_wire import OwnerSteerStatus, owner_steer_rpc_status
from ..review_figures import figures_row
from ..set_aside import SET_ASIDE, SetAside
from ..side_panel import profile_side_agents
from ..turn_failure import turn_failure_detail, turn_failure_label, turn_failure_meta
from ..wire import SideTurnPhase

__all__ = [
    "NOTICE_KINDS",
    "SHIPPED_RECIPIENTS",
    "add_briefs",
    "agent_progress",
    "message_fields",
    "message_subagent",
    "notice_items",
    "progress_fields",
    "running_facts",
    "send_steer",
    "side_turn_faults",
    "thread_recipients",
    "totals_partial",
]

_FAILED_PHASES = frozenset({"failed", "errored", "timed_out", "budget_exceeded"})
_FAULT_LOOKUP_MAX = 16

_NOTICE, _REVIEW = "agent.notice", "advisor.review.finished"
NOTICE_KINDS = frozenset({_NOTICE, _REVIEW, STALLED, SET_ASIDE})
_TEXT_MAX = 8000
_BRIEF_MAX = 640
_MESSAGE_MAX = 400
_STOPPED = "Stopped"  # `Standing.STOPPED`; the public build may lack the package that has it
SHIPPED_RECIPIENTS = frozenset({"core", "manager", "side", "visualizer"})
_STOPPABLE = frozenset({SideTurnPhase.RUNNING, SideTurnPhase.AWAITING_APPROVAL})


def add_briefs(rows: Iterable[dict[str, Any]], field: str) -> None:
    """Give each row whose FIELD has formulas a `brief`: what the agent list, which has one line, says of it."""
    from ..transcript_markdown import one_line_formulas

    for row in rows:
        text = row.get(field) or ""
        if ("$" in text or "\\" in text) and (brief := one_line_formulas(text)[:_BRIEF_MAX]) != text[:_BRIEF_MAX]:
            row["brief"] = brief


def thread_recipients(owner: Mapping[str, Any]) -> frozenset[str]:
    """Core plus every side agent of this run, custom ones included."""
    opened = {node["id"] for node in owner["nodes"] if node["class"] == "side"}
    return SHIPPED_RECIPIENTS | set(profile_side_agents(owner.get("profile") or {}).values()) | opened


def notice_items(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    """An agent's alert, its stall, the figures its review states, or what the runtime set aside, as a Core thread row."""
    data = event["payload"]
    if event["kind"] == _REVIEW:
        if (figures := figures_row(data)) is None:
            return []
        agent, kind, text = "advisor", figures.title, figures.text
    elif event["kind"] == STALLED:
        stall = Stall.decode(data)
        agent, kind, text = stall.role, INCIDENT_LABELS[Cause.STALLED], stall.label
    elif event["kind"] == SET_ASIDE:
        aside = SetAside.decode(data)
        agent, kind, text = None, aside.title, aside.detail
    else:
        agent, kind, text = data["from"], "Warning" if data["level"] == "warning" else "Notice", data["text"]
    return [{"seq": event["seq"], "turn": event.get("turn"), "recipient": "core", "role": "notice",
             "label": kind if agent is None else f"{agent_name(agent)} · {kind}",
             "text": text[:_TEXT_MAX] + ("…" if len(text) > _TEXT_MAX else "")}]


def running_facts(activity: Mapping[str, Any]) -> dict[str, Any]:
    """The turn Stop may name, only while the runtime reports it open."""
    facts = {"inference_at": activity.get("inference_at")}
    return {**facts, "turn": activity["turn"]} if activity.get("phase") in _STOPPABLE else facts


def progress_fields(agent, key: str, progress: AgentProgress) -> dict[str, Any]:
    """Labels of the agent's latest step and turn. A fact this client does not have is left out."""
    step, output = agent.tool if agent.tool is not None else ("", ())
    incident = progress.incidents.current(key)
    fields = {
        "step": agent.activity or step, "output": list(output), "check": progress.check_label(key),
        "reads": progress.reads_label(key), "usage": progress.usage_label(key),
        "total": progress.total_label(key) if agent.group == "side" else "",
        "delivery": progress.handoff_label(key) if agent.group == "subagents" else "",
        "elapsed": elapsed_label(agent.elapsed_ms) if agent.elapsed_ms is not None else "",
        "stopped_by": agent.stopped_by if agent.standing == _STOPPED else "",
    }
    if incident is not None:
        fields |= incident.wire(incident.subject if incident.recovery is Recovery.SEND_AGAIN
                                else progress.incidents.provider(key))
    return {name: value for name, value in fields.items() if value}


def message_fields(progress: AgentProgress, key: str, turn: str | None, *, ended: bool) -> dict[str, Any]:
    """The turn a message to this subagent may name now, else the runtime's code for refusing one.

    Beside it, what became of the messages already sent to it.
    """
    sent = [{"text": row.text[:_MESSAGE_MAX] + ("…" if len(row.text) > _MESSAGE_MAX else ""),
             "operation": row.operation, "status": row.status.desktop_value, "label": row.label}
            for row in progress.messages.of(key)]
    target = ({"message_turn": turn} if progress.messages.reads(turn) and not ended
              else {"message_refusal": "subagent_finished" if ended else "subagent_input_unsupported"})
    return {**target, **({"messages": sent} if sent else {})}


def send_steer(client, turn: str, text: str, operation: str) -> dict[str, str]:
    """Send one message into a running turn. The journal, not this answer, says when it was read."""
    from ..live_turns import paste_tokens

    if paste_tokens(text):
        raise ValueError("steering_requires_plain_text")
    outcome = client.send("steer", id=turn, operation=operation, message=text).get("outcome")
    if outcome == "rejected":
        raise ValueError("steering_refused")
    status = owner_steer_rpc_status(outcome)
    if status is None:
        try:  # a message sent again reads back as what became of it
            status = OwnerSteerStatus(outcome)
        except ValueError as error:
            raise ValueError("steering_refused") from error
    return {"operation": operation, "turn": turn, "status": status.value}


def message_subagent(client, owner: Mapping[str, Any], role: str, turn: str, text: str, operation: str) -> dict[str, str]:
    """The named turn must be this subagent's own; the runtime decides whether it still reads messages."""
    if not (any(node["id"] == role and node["class"] == "subagent" for node in owner["nodes"])
            and any(fact["role"] == role and fact["turn"] == turn for fact in owner["side_activity"])):
        raise ValueError("desktop_turn_changed")
    receipt = send_steer(client, turn, text, operation)
    return {**receipt, "label": MESSAGE_LABELS[OwnerSteerStatus(receipt["status"])]}


def agent_progress(local, epoch: str, owner: Mapping[str, Any], events: Iterable[Mapping[str, Any]],
                   reservations: Iterable[Mapping[str, Any]] = ()) -> AgentProgress:
    """The progress of this run's agents, kept on the owner pipe across the moving event window.

    A new run, a new epoch or a gap in the events starts again from the runtime's snapshot.
    RESERVATIONS are the turns that still run, some of them older than the events.
    """
    events = tuple(events)
    key = (local.client.run, epoch)
    held, cursor, progress = getattr(local, "desktop_progress", (None, 0, None))
    first = events[0]["seq"] if events else cursor + 1
    if held != key or cursor < first - 1 or (events and cursor > events[-1]["seq"]):
        # The record of a run only grows, so what was added up of this run still holds.
        totals = progress.totals if progress is not None and held[0] == local.client.run else AgentTotals()
        cursor, progress = 0, AgentProgress()
        progress.totals = totals
        for event in reservations:
            progress.messages.observe(event)
    profile = owner.get("profile") or {}
    progress.configure(profile_side_agents(profile), profile.get("side"))
    for event in events:
        if event["seq"] > cursor:
            progress.observe(event)
            cursor = event["seq"]
    progress.restore(owner["side_activity"], owner.get("automation"), pauses=owner.get("provider_pauses"))
    progress.totals.read(local.client)
    local.desktop_progress = (key, cursor, progress)
    return progress


def side_turn_faults(
    client: Any,
    events: Iterable[Mapping[str, Any]],
    activity_by_role: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, str]]:
    """Fault diagnostics keyed by turn id for failed side-agent turns.

    Reads `events` first and falls back to read-only SQLite lookup when a failed
    side turn's `turn.finished` event aged out of the recent history window.
    """
    turn_models: dict[str, str] = {}
    raw_faults: dict[str, Mapping[str, Any]] = {}
    for event in events:
        kind = event.get("kind")
        data = event.get("payload")
        if not isinstance(data, Mapping):
            continue
        turn_id = event.get("turn") or data.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            continue
        if kind == "turn.reserved":
            model = data.get("model")
            if isinstance(model, str) and model.strip():
                turn_models[turn_id] = model.strip()
        elif kind == "turn.finished":
            outcome = data.get("outcome")
            outcome_kind = outcome.get("kind") if isinstance(outcome, Mapping) else outcome
            fault = data.get("fault")
            if outcome_kind == "failed" and isinstance(fault, Mapping):
                raw_faults[turn_id] = fault

    missing: list[str] = []
    seen_missing: set[str] = set()
    for fact in activity_by_role.values():
        phase = fact.get("phase")
        turn_id = fact.get("turn")
        if (
            phase in _FAILED_PHASES
            and isinstance(turn_id, str)
            and turn_id
            and turn_id not in raw_faults
            and turn_id not in seen_missing
        ):
            seen_missing.add(turn_id)
            missing.append(turn_id)
    if missing:
        state = getattr(client, "state", None)
        run = getattr(client, "run", None)
        db_path = Path(state) / "journal.sqlite" if state is not None else None
        if db_path is not None and isinstance(run, str) and run and db_path.is_file():
            try:
                with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)) as db:
                    for turn_id in missing[:_FAULT_LOOKUP_MAX]:
                        # A wake causes the reservation. The reservation in turn causes
                        # completion. Only the recorded turn identifies both events.
                        rows = db.execute(
                            "SELECT e.kind, e.payload FROM fact_metadata m JOIN events e USING(run,seq) "
                            "WHERE m.run = ? AND m.turn = ? AND e.kind IN ('turn.reserved', 'turn.finished') "
                            "ORDER BY m.seq DESC LIMIT 2",
                            (run, turn_id),
                        ).fetchall()
                        for kind, raw_payload in rows:
                            try:
                                payload = json.loads(raw_payload) if isinstance(raw_payload, str) else {}
                            except ValueError:
                                continue
                            if not isinstance(payload, Mapping):
                                continue
                            if kind == "turn.reserved" and turn_id not in turn_models:
                                model = payload.get("model")
                                if isinstance(model, str) and model.strip():
                                    turn_models[turn_id] = model.strip()
                            elif kind == "turn.finished" and turn_id not in raw_faults:
                                outcome = payload.get("outcome")
                                outcome_kind = outcome.get("kind") if isinstance(outcome, Mapping) else outcome
                                fault = payload.get("fault")
                                if outcome_kind == "failed" and isinstance(fault, Mapping):
                                    raw_faults[turn_id] = fault
            except (sqlite3.Error, OSError):
                pass

    resolved: dict[str, dict[str, str]] = {}
    for turn_id, fault in raw_faults.items():
        model = turn_models.get(turn_id)
        service = fault.get("service")
        provider = service.strip() if isinstance(service, str) and service.strip() else None
        info: dict[str, str] = {}
        try:
            label = turn_failure_label({"fault": fault})
        except (KeyError, TypeError, ValueError):
            label = ""
        if isinstance(label, str) and label.strip() and label.strip() != fault.get("code"):
            info["fault_label"] = label.strip()
        code = fault.get("code")
        if isinstance(code, str) and code.strip():
            info["fault_code"] = code.strip()
        meta = turn_failure_meta(fault, model=model, provider=provider)
        if meta:
            info["fault_meta"] = meta
        detail = turn_failure_detail(fault, model=model, provider=provider)
        if detail:
            info["fault_detail"] = detail
        if info:
            resolved[turn_id] = info
    return resolved


def totals_partial(local) -> bool:
    """The agents' totals are still being added up: the next frame has more of them."""
    return local.desktop_progress[2].totals.partial
