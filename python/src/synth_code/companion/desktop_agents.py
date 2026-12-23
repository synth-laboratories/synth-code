"""Side-agent and subagent facts of the Mac thread: alerts, running turns, progress and message targets.

The words come from `agent_labels` and the facts from `agent_progress`, the same two modules the
terminal panels use, so the Mac app shows what F2 and F3 show.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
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
    "thread_recipients",
    "totals_partial",
]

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
        fields |= {
            # The app shows the kind as a word of its own, so what was measured says more than the cause's name.
            "incident": incident.detail or incident.cause_label, "incident_kind": incident.kind.value,
            "recovery": incident.recovery.value if incident.recovery is not None else "",
            # The input to send again, or the provider to resume or sign in to.
            "incident_subject": incident.subject if incident.recovery is Recovery.SEND_AGAIN
            else progress.incidents.provider(key),
        }
    return {name: value for name, value in fields.items() if value}


def message_fields(progress: AgentProgress, key: str, turn: str | None, *, ended: bool) -> dict[str, Any]:
    """The turn a message to this subagent may name now, else the runtime's code for refusing one.

    Beside it, what became of the messages already sent to it.
    """
    sent = [{"text": row.text[:_MESSAGE_MAX] + ("…" if len(row.text) > _MESSAGE_MAX else ""),
             "operation": row.operation, "status": row.status.value, "label": row.label}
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


def totals_partial(local) -> bool:
    """The agents' totals are still being added up: the next frame has more of them."""
    return local.desktop_progress[2].totals.partial
