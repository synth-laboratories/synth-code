"""Read-only attribution for an Advisor review in the original native journal."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .limits import LIMITS

__all__ = ["explain_native_review", "native_review_overlay"]

# Keep native terminal inspection bounded around the selected event. A nearby record
# must still carry the run's exact review, message, decision, or source identity.
_NATIVE_CONTEXT_PAGES = LIMITS.workflow_explanation_pages_max
_NATIVE_REVIEWS = ("advisor.review.finished", "advisor.review.incomplete")


def _native_review_source(row: Mapping[str, Any]) -> set[int]:
    body = row["payload"]
    scope = body.get("review_scope") or {}
    return {
        seq for seq in (body.get("grade_seq"), body.get("source_fact_seq"), scope.get("signal_seq"))
        if type(seq) is int
    }


def _native_communication(review, rows, by_seq, *, complete):
    body = review["payload"]
    seq = body.get("message_seq")
    if seq is None:
        return {"state": "no_message", "received_by_core": False}
    message = by_seq.get(seq)
    if (
        message is None or message["kind"] != "agent.message"
        or message["actor"] != "advisor" or message["payload"].get("to") != "core"
    ):
        return {"state": "insufficient_evidence", "message_seq": seq, "received_by_core": None}

    def matches(row, kind, actor):
        payload = row["payload"]
        return (
            row["kind"] == kind and row["actor"] == actor and row["seq"] > review["seq"]
            and payload.get("review_id") == body["review_id"]
            and payload.get("message_seq") == seq and payload.get("recipient") == "core"
        )

    included = next((row for row in rows if matches(row, "advisor.handoff_included", "engine")), None)
    result = {"state": "unconfirmed_delivery" if complete else "insufficient_evidence",
              "message_seq": seq, "received_by_core": None}
    if included is None:
        return result
    request_seq = included["payload"].get("request_seq")
    request = by_seq.get(request_seq)
    if request is None or request["kind"] not in ("step.requested", "turn.reserved"):
        return result
    resolved = next((
        row for row in rows if matches(row, "advisor.handoff_resolved", "core")
        and row["payload"].get("request_seq") == request_seq
    ), None)
    return result | {
        "state": "resolved" if resolved else "received", "received_by_core": True,
        "receipt_seq": included["seq"], "request_seq": request_seq,
        "disposition_seq": resolved["seq"] if resolved else None,
        "disposition": resolved["payload"]["disposition"] if resolved else None,
        "core_turn": resolved["payload"]["core_turn"] if resolved else None,
    }


def _native_delegated_steps(rows, core_turn):
    if core_turn is None:
        return []
    children = [
        row for row in rows if row["kind"] == "node.opened" and row["actor"] == "core"
        and row["payload"].get("parent") == "core"
        and row["payload"].get("opened_by_turn") == core_turn
    ]
    settled = {
        row["payload"]["from"]: row for row in rows
        if row["kind"] == "agent.message" and row["payload"].get("settlement_cause")
        and row["payload"].get("to") == "core" and row["actor"] == row["payload"].get("from")
    }
    return [
        {
            "owner": child["payload"]["node"], "goal": child["payload"]["goal"],
            "assigned_seq": child["seq"],
            "result_seq": receipt["seq"] if (receipt := settled.get(child["payload"]["node"])) else None,
            "settlement": receipt["payload"]["settlement_cause"] if receipt else None,
        }
        for child in children
    ]


def _native_paired_dependencies(review, rows, complete):
    scope = review["payload"]["review_scope"]
    current = max((
        row["seq"] for row in rows if row["kind"] == "glyph.paired_evidence"
        and row["payload"].get("source") == scope["source"]
        and type(row["payload"].get("source_fact")) is int
    ), default=None)
    signal = scope["signal_seq"]
    head = next((row["payload"] for row in rows if row["seq"] == current), {})
    if head.get("withdrawn"):
        state = "retracted"
    elif current is not None and current > signal:
        state = "superseded"
    elif current == signal and complete:
        state = "retained"
    else:
        state = "insufficient_evidence"
    return {
        "state": state, "binding_seq": signal, "source_fact_seq": scope["source_fact_seq"],
        "criterion_digest": scope["criterion_digest"],
        "recorded_signal_disposition": scope.get("signal_disposition"),
        "withdrawn": scope.get("withdrawn"),
        "results": review["payload"].get("paired_worlds", []),
    }


def _native_dependencies(review, rows, by_seq, *, complete):
    body = review["payload"]
    if body.get("scope_kind") == "paired_producer" and body.get("review_scope"):
        return _native_paired_dependencies(review, rows, complete)
    decision = body.get("decision_id")
    bound = next((
        row for row in rows if row["kind"] == "advisor.decision.opened" and row["actor"] == "owner"
        and row["seq"] < review["seq"]
        and (binding := row["payload"]["binding"]).get("decision_id") == decision
        and binding.get("grade_seq") == body.get("grade_seq")
        and binding.get("candidate") == body.get("candidate")
        and binding.get("policy_revision") == body.get("policy_revision")
    ), None) if decision else None
    if bound is None:
        return {"state": "insufficient_evidence", "results": []}
    latest = {
        (row["payload"]["source"], row["payload"]["kind"]): row["seq"]
        for row in rows if row["kind"] == "source.fact"
    }
    results = []
    for head in bound["payload"]["binding"]["dependencies"]:
        wanted = head["seq"]
        fact = by_seq.get(wanted)
        current = latest.get((head["source"], head["kind"]))
        if current is not None and current > wanted:
            status = "superseded"
        elif fact is not None and complete and current == wanted:
            status = "retained"
        else:
            status = "insufficient_evidence"
        results.append(head | {"current_seq": current, "status": status})
    decision_row = next((
        row for row in reversed(rows)
        if row["kind"] in ("advisor.decision.blocked", "advisor.decision.advanced")
        and row["actor"] == "core" and row["seq"] > review["seq"]
        and row["payload"].get("decision_id") == decision
        and row["payload"].get("review_id") == body["review_id"]
    ), None)
    return {
        "state": "recorded", "binding_seq": bound["seq"], "results": results,
        "decision_seq": decision_row["seq"] if decision_row else None,
        "blocking_reason": decision_row["payload"].get("reason") if decision_row else None,
    }


def explain_native_review(client, selected: int, cursor: int) -> dict[str, Any]:
    """Read the selected review or its source in the attached owner's journal."""
    from .history import events

    if client.viewer is not None:
        raise ValueError("Attach as the workspace owner to inspect a native workflow")
    if not 0 < selected <= cursor:
        raise ValueError("Select a retained workflow event")
    target = client.event(selected)
    radius = LIMITS.client_event_page_rows * (_NATIVE_CONTEXT_PAGES // 2 - 1)
    start, stop = max(0, selected - radius), min(cursor, selected + radius)
    rows = list(events(client, after=start, until=stop, page_max=_NATIVE_CONTEXT_PAGES))
    by_seq = {row["seq"]: row for row in rows}
    if target["kind"] in _NATIVE_REVIEWS:
        reviews = [target]
    else:
        reviews = [
            row for row in rows if row["kind"] in _NATIVE_REVIEWS
            and selected in _native_review_source(row)
        ]
    source_cursor = target["payload"].get("event") if target["kind"] == "workflow.reviewed" else selected
    matching_receipts = [
        {"seq": row["seq"], **row["payload"]}
        for row in rows if row["kind"] == "workflow.reviewed"
        and row["payload"].get("event") == source_cursor and row["cause"] == source_cursor
    ]
    summary = {"run": client.run, "event_cursor": selected, "event_kind": target["kind"],
               "inspected_through": stop, "workflow_receipts": matching_receipts}
    if target["kind"] == "glyph.paired_evidence":
        signal = target["payload"]
        summary["condition"] = {
            "source_fact": signal.get("source_fact"), "revision": signal.get("criterion_digest"),
            "checks": signal.get("owner_checks"), "applied": signal.get("owner_checks_applied"),
            "unresolved": signal.get("owner_check_unresolved"), "disposition": signal.get("disposition"),
            "withdrawn": signal.get("withdrawn"),
        }
    if len(reviews) != 1:
        return summary | {"outcome": "workflow_recorded" if matching_receipts else "insufficient_evidence",
                          "review_candidates": [row["seq"] for row in reviews]}
    review = reviews[0]
    body = review["payload"]
    if review["kind"] == "advisor.review.incomplete":
        return summary | {"outcome": "insufficient_evidence", "review_seq": review["seq"],
                          "ownership": {"role": "advisor", "turn": body.get("review_id")}}
    complete = stop == cursor
    communication = _native_communication(review, rows, by_seq, complete=complete)
    # A review's policy pin or another workflow receipt on the same source event does
    # not establish that a versioned workflow admitted the Advisor's turn.
    return summary | {
        "outcome": body.get("outcome"), "review_seq": review["seq"],
        "scope_kind": body.get("scope_kind"),
        "review_scope": body.get("review_scope"),
        "review_policy_revision": body.get("policy_revision"),
        "workflow_revision": None,
        "cooldown": None,
        "grants": None,
        "missing_evidence": ["workflow_revision", "cooldown", "grants"],
        "criteria_revision": body.get("criterion_digest"), "reason": body.get("reason"),
        "visible_inputs": body.get("evidence", []), "source_cursors": sorted(_native_review_source(review)),
        "ownership": {"role": review["actor"], "turn": body.get("advisor_turn"),
                      "delegated_steps": _native_delegated_steps(rows, communication.get("core_turn"))},
        "communication": communication,
        "dependencies": _native_dependencies(review, rows, by_seq, complete=complete),
    }


def native_review_overlay(client, selected: int, cursor: int) -> str:
    return json.dumps(explain_native_review(client, selected, cursor), ensure_ascii=False, indent=2)
