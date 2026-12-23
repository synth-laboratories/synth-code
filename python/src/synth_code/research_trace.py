"""Resolve a policy turn and its paired grades from committed events."""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from difflib import unified_diff
from typing import Any

from .file_edit_facts import is_file_edit
from .history_wire import input_text
from .protocol import Event
from .research_events import research_event

__all__ = ["PolicyTrace", "seed_lines"]


@dataclass(frozen=True, slots=True)
class PolicyTrace:
    input: Event | None
    observation: Event | None
    interpretation_turn: Event | None
    interpretation: Event | None
    recommendation: Event | None
    edit_request: Event | None
    edit_turn: Event | None
    edit_completion: Event | None
    proposal: Event | None
    approval: Event | None
    claim: Event | None
    applied: Event | None
    baseline_hash: str | None
    candidate_hash: str | None
    grades: list[Event]
    panels: dict[int, list[Event]]
    gaps: list[str]
    edit_diff: list[str] | None
    diff_truncated: bool

    @classmethod
    def from_events(
        cls,
        rows: Iterable[Event],
        run: str,
        turn_id: str,
        *,
        edit_content: Callable[[dict], str],
    ) -> PolicyTrace:
        journal = _Journal(rows, edit_content)
        turn = journal.reservations.get(turn_id)
        if turn is None:
            raise ValueError(f"Unknown turn {turn_id!r} in run {run!r}")
        input_event = journal.source(turn)
        if input_event and input_event["kind"] == "effect.proposed" and is_file_edit(input_event):
            edit_request = input_event
            edit_turn = turn
            recommendation = journal.source(edit_request, "side.recommendation")
            interpretation = journal.source(recommendation, "turn.finished")
            reservation = journal.source(interpretation, "turn.reserved")
            input_event = journal.source(reservation)
        else:
            reservation = turn
            interpretation = journal.child(turn, "turn.finished", turn=turn_id)
            recommendation = journal.child(interpretation, "side.recommendation")
            edit_request = journal.child(recommendation, "effect.proposed", kind="file_edit")
            edit_turn = journal.child(edit_request, "turn.reserved", role="core")
        observation = journal.source(input_event, "experiment.observation")
        effect = edit_request["payload"].get("id") if edit_request else None
        edit_turn_id = edit_turn["turn"] if edit_turn else None
        completed = journal.child(edit_turn, "turn.finished", turn=edit_turn_id)
        proposal = journal.child(completed, "effect.proposed", effect=effect)
        approval = journal.child(proposal, "effect.approved", effect=effect)
        claim = journal.child(approval, "effect.claimed", effect=effect)
        dispatch = None
        while claim is not None:
            dispatch = journal.child(claim, "effect.dispatching", effect=effect)
            if dispatch is not None:
                break
            claim = journal.child(claim, "effect.claimed", effect=effect)
        in_doubt = journal.child(dispatch, "effect.in_doubt", effect=effect)
        applied = journal.child(dispatch, "effect.succeeded", effect=effect)
        if applied is None:
            applied = journal.child(
                in_doubt or dispatch,
                "effect.reconciled",
                effect=effect,
                result="succeeded",
            )
        baseline = edit_request["payload"].get("before") if edit_request else None
        content = journal.verified_content(completed, proposal)
        if proposal and edit_request:
            proposed = proposal["payload"]
            if proposed.get("before") != baseline or proposed.get("target") != edit_request[
                "payload"
            ].get("target"):
                content = None
        candidate = _content_hash(content) if content is not None else None

        gaps = []
        if not observation:
            gaps.append("No grade observation is linked to the interpretation input.")
        if not _advice_in_request(recommendation, edit_request) or not edit_turn:
            gaps.append(
                "No matching recommendation text was verified in the editor's reserved input."
            )
        if not (approval and applied):
            gaps.append("No complete approval and application chain was found for this edit.")
        if not candidate:
            gaps.append("The editor output could not be verified against the proposal digest.")

        edit_diff = None
        diff_truncated = False
        if edit_request and proposal and content is not None and baseline:
            target = proposal["payload"]["target"]
            if target == edit_request["payload"].get("target"):
                prior = journal.prior_content(edit_request, target, baseline)
                if prior is not None:
                    edit_diff, diff_truncated = _bounded_diff(target, prior, content)
        if edit_diff is None:
            gaps.append("Verified before and after source was unavailable for a code diff.")

        grades = journal.grades(applied, observation, baseline, candidate)
        return cls(
            input=input_event,
            observation=observation,
            interpretation_turn=reservation,
            interpretation=interpretation,
            recommendation=recommendation,
            edit_request=edit_request,
            edit_turn=edit_turn,
            edit_completion=completed,
            proposal=proposal,
            approval=approval,
            claim=claim,
            applied=applied,
            baseline_hash=baseline,
            candidate_hash=candidate,
            grades=grades,
            panels=journal.panels,
            gaps=gaps,
            edit_diff=edit_diff,
            diff_truncated=diff_truncated,
        )

    def for_seed(self, run: str, turn_id: str, seed: int) -> dict[str, Any]:
        matches = [event for event in self.grades if event["payload"]["pair"]["seed"] == seed]
        gaps = list(self.gaps)
        comparison = None
        if len(matches) == 1:
            comparison = matches[0]
        elif matches:
            gaps.append("Multiple paired grades match this seed and policy revision.")
        else:
            gaps.append("No paired grade matches this seed and the applied policy revision.")

        pair = comparison["payload"]["pair"] if comparison else None
        panel = None
        delta = None
        if comparison:
            panel_rows = self.panels.get(comparison["seq"], [])
            if panel_rows:
                panel = panel_rows[-1]
            delta = _score_delta(pair)
            if delta is None:
                gaps.append("A numeric score delta is unavailable for this disposition.")
            if self.applied and comparison["cause"] != self.applied["seq"]:
                gaps.append(
                    "The grade is matched by policy hashes. This grade has no direct "
                    "causal link to the applied edit in the journal."
                )
            gaps.append("The paired grade provides no action-level explanation for this seed.")
        input_case = _input_case(self.input, seed)
        if input_case is None:
            gaps.append("The interpretation input has no structured case for this seed.")

        return {
            "run": run,
            "turn": turn_id,
            "seed": seed,
            "input": self.input,
            "observation": self.observation,
            "interpretation_turn": self.interpretation_turn,
            "interpretation": self.interpretation,
            "input_case": input_case,
            "recommendation": self.recommendation,
            "advice_received": bool(
                self.edit_turn and _advice_in_request(self.recommendation, self.edit_request)
            ),
            "edit_request": self.edit_request,
            "edit_turn": self.edit_turn,
            "edit_completion": self.edit_completion,
            "proposal": self.proposal,
            "approval": self.approval,
            "claim": self.claim,
            "applied": self.applied,
            "baseline_hash": self.baseline_hash,
            "candidate_hash": self.candidate_hash,
            "comparison": comparison,
            "pair": pair,
            "delta": delta,
            "panel": panel,
            "gaps": gaps,
            "edit_target": self.proposal["payload"]["target"] if self.proposal else None,
            "edit_diff": self.edit_diff,
            "diff_truncated": self.diff_truncated,
        }


def seed_lines(report: dict[str, Any]) -> list[str]:
    """Render the observed score and the journal links used to trace it."""
    lines = [f"{report['run']} / {report['turn']} / Seed {report['seed']}"]
    pair = report["pair"]
    if pair:
        lines.append(f"Paired {pair['metric']} · {pair['split']} · {pair['disposition']}")
        baseline = pair.get("baseline")
        candidate = pair.get("candidate")
        delta = report["delta"]
        baseline_text = str(baseline) if baseline is not None else "unavailable"
        candidate_text = str(candidate) if candidate is not None else "unavailable"
        delta_text = f"{delta:+g}" if delta is not None else "unavailable"
        lines.append(f"Baseline {baseline_text} → candidate {candidate_text} · Δ {delta_text}")
    else:
        lines.append("Paired score unavailable")
    lines.extend(report["gaps"])
    case = report["input_case"]
    if case is not None:
        lines.append("Seed case supplied to the side agent")
        lines.append(json.dumps(case, ensure_ascii=False, sort_keys=True))
    if report["advice_received"]:
        lines.append("The editor's reserved input included the recommendation.")
    if report["edit_target"] and report["applied"]:
        lines.append(f"Approved edit applied to {report['edit_target']}")
    panel = report["panel"]
    if panel:
        lines.append(f"Decision · {panel['payload']['choice']}")
    for field, label in (
        ("observation", "Grade observation"),
        ("input", "Interpretation input"),
        ("interpretation_turn", "Interpretation reservation"),
        ("interpretation", "Interpretation completed"),
        ("recommendation", "Recommendation"),
        ("edit_request", "Editor input"),
        ("edit_turn", "Editor reservation"),
        ("edit_completion", "Editor completed"),
        ("proposal", "Edit proposal"),
        ("approval", "Edit approval"),
        ("claim", "Edit claimed"),
        ("applied", "Edit applied"),
        ("comparison", "Paired grade"),
        ("panel", "Decision panel"),
    ):
        event = report[field]
        if event:
            citation = f"{label} · #{event['seq']} ← #{event['cause']}"
            if field == "edit_request" and report["advice_received"]:
                citation += " · recommendation received"
            lines.append(citation)
            summary = event["payload"].get("summary")
            if field in {"input", "recommendation", "panel"} and isinstance(summary, str):
                lines.extend(summary.splitlines())
    if report["baseline_hash"]:
        lines.append(f"Baseline SHA-256 {report['baseline_hash']}")
    if report["candidate_hash"]:
        lines.append(f"Candidate SHA-256 {report['candidate_hash']}")
    if report["edit_diff"] is not None:
        lines.append(f"Verified code diff · {report['edit_target']}")
        lines.extend(report["edit_diff"])
        if report["diff_truncated"]:
            lines.append("Diff truncated")
    return lines


class _Journal:
    def __init__(self, rows: Iterable[Event], edit_content: Callable[[dict], str]) -> None:
        self.by_seq = {}
        self.children = defaultdict(list)
        self.reservations = {}
        self.panels = defaultdict(list)
        self.edit_content = edit_content
        for raw in rows:
            event = research_event(raw)
            self.by_seq[event["seq"]] = event
            self.children[(event["cause"], event["kind"])].append(event)
            if event["kind"] == "turn.reserved":
                self.reservations[event["turn"]] = event
            elif event["kind"] == "research.panel.revised":
                self._index_panel(event)

    def verified_content(self, completion: Event | None, proposal: Event | None) -> str | None:
        if completion is None or proposal is None:
            return None
        payload = completion["payload"]
        if payload["outcome"]["kind"] != "completed" or "edit_ref" not in payload:
            return None
        content = self.edit_content(payload["edit_ref"])
        return _verified_content(content, proposal)

    def source(self, event: Event | None, kind: str | None = None) -> Event | None:
        source = self.by_seq.get(event["cause"]) if event else None
        if source and (kind is None or source["kind"] == kind):
            return source
        return None

    def child(
        self, event: Event | None, event_kind: str, *, turn: str | None = None, **fields: Any
    ) -> Event | None:
        if event is None:
            return None
        matches = [
            child
            for child in self.children[(event["seq"], event_kind)]
            if (turn is None or child["turn"] == turn)
            and all(child["payload"].get(key) == value for key, value in fields.items())
        ]
        return matches[0] if len(matches) == 1 else None

    def prior_content(self, request: Event, target: str, digest: str) -> str | None:
        for event in reversed(self.by_seq.values()):
            if event["seq"] >= request["seq"] or event["kind"] != "effect.proposed" or is_file_edit(event):
                continue
            if event["payload"].get("target") != target:
                continue
            content = self.verified_content(self.source(event, "turn.finished"), event)
            if content is not None and _content_hash(content) == digest:
                return content
        return None

    def grades(
        self,
        applied: Event | None,
        observation: Event | None,
        baseline: str | None,
        candidate: str | None,
    ) -> list[Event]:
        if not applied or not baseline or not candidate:
            return []
        return [
            event
            for event in self.by_seq.values()
            if event["kind"] == "experiment.paired_grade"
            and event["seq"] > applied["seq"]
            and (
                event["cause"] == applied["seq"]
                or observation is None
                or event["cause"] == observation["cause"]
            )
            and event["payload"]["pair"]["baseline_hash"] == baseline
            and event["payload"]["pair"]["candidate_hash"] == candidate
        ]

    def _index_panel(self, event: Event) -> None:
        grade = self.by_seq.get(event["payload"].get("grade"))
        if not grade or grade["kind"] != "experiment.paired_grade":
            return
        parent = self.source(event)
        if parent and parent["kind"] in {"side.recommendation", "research.policy.selected"}:
            wake = self.source(parent)
            if wake and wake["kind"] == "turn.finished":
                reservation = self.source(wake, "turn.reserved")
                wake = self.source(reservation, "wake.scheduled")
            if wake and (
                wake["kind"] == "core.agent.woken"
                or (wake["kind"] == "wake.scheduled" and wake["payload"].get("origin") == "advice")
            ):
                parent = self.source(wake)
        elif parent and parent["kind"] == "advice.paused":
            parent = self.source(parent)
        if parent == grade and event["payload"].get("seed") == grade["payload"]["pair"]["seed"]:
            self.panels[grade["seq"]].append(event)


def _advice_in_request(recommendation: Event | None, edit_request: Event | None) -> bool:
    if not recommendation or not edit_request:
        return False
    advice = recommendation["payload"].get("summary")
    instruction = edit_request["payload"].get("summary")
    return isinstance(advice, str) and bool(advice) and advice == instruction


def _verified_content(content: str, proposal: Event) -> str | None:
    proposed = proposal["payload"]
    action = proposed.get("action")
    if action == "replace":
        fields = (action, proposed["target"], content, proposed["before"])
    elif action == "create":
        fields = (proposed["target"], content)
    else:
        return None
    # These are the canonical proposal tuples used by src/journal.rs.
    canonical = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    if hashlib.sha256(canonical).hexdigest() != proposed["digest"]:
        return None
    return content


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _bounded_diff(target: str, before: str, after: str) -> tuple[list[str], bool]:
    lines = []
    bytes_used = 0
    for line in unified_diff(
        before.splitlines(),
        after.splitlines(),
        f"a/{target}",
        f"b/{target}",
        n=2,
        lineterm="",
    ):
        bytes_used += len(line.encode()) + 1
        if len(lines) == 40 or bytes_used > 4096:
            return lines, True
        lines.append(line)
    return lines, False


def _input_case(event: Event | None, seed: int) -> dict[str, Any] | None:
    if not event:
        return None
    if event["kind"] != "input.received":
        return None
    summary = input_text(event["payload"]["parts"])
    _, marker, text = summary.partition("Public case evidence: ")
    if not marker:
        return None
    try:
        cases = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(cases, list):
        return None
    return next(
        (case for case in cases if isinstance(case, dict) and case.get("seed") == seed),
        None,
    )


def _score_delta(pair: dict[str, Any]) -> float | None:
    if pair.get("disposition") != "scored":
        return None
    baseline, candidate = pair.get("baseline"), pair.get("candidate")
    if all(type(value) in (int, float) and math.isfinite(value) for value in (baseline, candidate)):
        return candidate - baseline
    return None
