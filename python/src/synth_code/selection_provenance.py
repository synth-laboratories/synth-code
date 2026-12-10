"""Shared selection packets, Manager grouping, guided walkthroughs, provenance Q&A, and 2-viewer isolation (SYN-6505)."""

from __future__ import annotations

import copy
import hashlib
import hmac
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from secrets import token_hex
from typing import Any

from .cohort_selection import (
    CohortRefused,
    TimeAnchor,
    ViewerLocalState,
    canonical_digest,
    parse_selection,
    require_keys,
    require_nonempty_str,
    require_sha256,
)
from .limits import LIMITS

__all__ = [
    "PACKET_FORMAT", "AgentSuggestion", "ClaimKind", "FrameAnnotation", "GuidedWalkthrough",
    "PacketTargetKind", "PendingDecisionGroup", "ProducerRef", "ProvenanceAnswer",
    "ProvenanceClaim", "SelectionError", "SelectionRefusalCode", "SharedSelectionPacket",
    "SuggestionUrgency", "ViewerAccess", "ViewerLease", "ViewerSessionHub", "WalkthroughAction",
    "WalkthroughStatus", "WalkthroughStep", "group_manager_suggestions",
    "validate_provenance_answer",
]

PACKET_FORMAT = "synth.shared-selection-packet.v1"
_AGGREGATE_HINT_RE = re.compile(
    r"\b(mean|average|avg|median|overall|total|aggregate|delta|gain|gains|loss|losses|rate)\b|%",
    re.IGNORECASE,
)


class SelectionRefusalCode(StrEnum):
    """Typed fail-closed refusal codes for SYN-6505 shared selection and provenance flows."""

    INVALID_PACKET = "selection_packet_invalid"
    UNKNOWN_FIELDS = "selection_packet_unknown_fields"
    REVISION_MISMATCH = "selection_packet_revision_mismatch"
    ANNOTATION_INVALID = "frame_annotation_invalid"
    DECISION_GROUP_INVALID = "decision_group_invalid"
    WALKTHROUGH_INVALID = "walkthrough_invalid"
    UNGROUNDED_AGGREGATE = "provenance_bare_aggregate_refused"
    MISSING_CITATION = "provenance_missing_citation_refused"
    FORGED_CITATION = "provenance_forged_citation_refused"
    INFERENCE_UNMARKED = "provenance_inference_unmarked"
    VIEWER_READ_ONLY = "viewer_lease_read_only"
    VIEWER_UNKNOWN = "viewer_lease_unknown"
    VIEWER_LEASE_EXPIRED = "viewer_lease_expired"
    VIEWER_CROSS_SESSION = "viewer_cross_session_refused"


class SelectionError(ValueError):
    """Typed boundary refusal for shared selections, provenance Q&A, and viewer isolation."""

    def __init__(self, code: SelectionRefusalCode, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code
        self.detail = detail

    def to_payload(self) -> dict[str, str]:
        return {"code": self.code.value, "detail": self.detail}


def _chk_str(
    value: object,
    field: str,
    max_chars: int = LIMITS.plugin_host_identity_chars_max,
    code: SelectionRefusalCode = SelectionRefusalCode.INVALID_PACKET,
) -> str:
    try:
        return require_nonempty_str(value, field, max_chars=max_chars)
    except CohortRefused as exc:
        raise SelectionError(code, exc.detail) from exc


def _chk_sha(value: object, field: str) -> str:
    try:
        return require_sha256(value, field)
    except CohortRefused as exc:
        raise SelectionError(SelectionRefusalCode.INVALID_PACKET, exc.detail) from exc


def _chk_keys(
    payload: object,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
    label: str = "object",
) -> Mapping[str, Any]:
    try:
        return require_keys(payload, required=required, optional=optional, label=label)
    except CohortRefused as exc:
        err = (
            SelectionRefusalCode.UNKNOWN_FIELDS
            if exc.code.value == "cohort_unknown_fields"
            else SelectionRefusalCode.INVALID_PACKET
        )
        raise SelectionError(err, exc.detail) from exc


def _chk_seqs(seqs: Sequence[int], field: str) -> tuple[int, ...]:
    if not seqs or len(seqs) > LIMITS.sim_output_evidence_refs_max:
        raise SelectionError(SelectionRefusalCode.INVALID_PACKET, f"{field} count out of bounds.")
    if any(type(item) is not int or item < 0 for item in seqs):
        raise SelectionError(SelectionRefusalCode.INVALID_PACKET, f"{field} must contain non-negative ints.")
    return tuple(sorted(set(seqs)))


def _verify_ref(ref: ProducerRef, authoritative: Mapping[str, str]) -> None:
    expected = authoritative.get(ref.record_id)
    if expected is None or not hmac.compare_digest(expected, ref.revision_sha256):
        raise SelectionError(
            SelectionRefusalCode.FORGED_CITATION,
            f"Forged or unknown citation {ref.record_id!r}@{ref.revision_sha256}.",
        )


@dataclass(frozen=True, slots=True)
class ProducerRef:
    """Exact pointer to an upstream producer `(record_id, revision_sha256)`."""

    record_id: str
    revision_sha256: str
    source_id: str = ""
    seq: int | None = None

    def __post_init__(self) -> None:
        _chk_str(self.record_id, "producer_ref.record_id")
        _chk_sha(self.revision_sha256, "producer_ref.revision_sha256")
        if self.source_id:
            _chk_str(self.source_id, "producer_ref.source_id")
        if self.seq is not None and (type(self.seq) is not int or self.seq < 0):
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "producer_ref.seq must be >= 0.")

    def identity(self) -> tuple[str, str]:
        return (self.record_id, self.revision_sha256)

    def to_payload(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "revision_sha256": self.revision_sha256,
            "source_id": self.source_id,
            "seq": self.seq,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ProducerRef:
        d = _chk_keys(
            payload,
            frozenset({"record_id", "revision_sha256"}),
            frozenset({"source_id", "seq"}),
            "ProducerRef",
        )
        return cls(d["record_id"], d["revision_sha256"], d.get("source_id", ""), d.get("seq"))


class PacketTargetKind(StrEnum):
    EPISODE_PAIR = "episode_pair"
    COHORT = "cohort"
    INTERVAL = "interval"
    TRACE_SPAN = "trace_span"
    DIFF = "diff"
    FRAME_ANNOTATION = "frame_annotation"


@dataclass(frozen=True, slots=True)
class FrameAnnotation:
    """Annotation on a single inspected frame, pinned to exact producer evidence."""

    annotation_id: str
    frame_id: str
    step: int
    label: str
    note: str
    producer_ref: ProducerRef
    aligned_step: int | None = None
    counterexample_ref: ProducerRef | None = None

    def __post_init__(self) -> None:
        ac = SelectionRefusalCode.ANNOTATION_INVALID
        _chk_str(self.annotation_id, "annotation_id", code=ac)
        _chk_str(self.frame_id, "frame_id", code=ac)
        _chk_str(self.label, "label", LIMITS.notice_title_chars, code=ac)
        _chk_str(self.note, "note", LIMITS.user_message_bytes_max, code=ac)
        if type(self.step) is not int or self.step < 0:
            raise SelectionError(ac, "step must be >= 0.")
        if self.aligned_step is not None and (type(self.aligned_step) is not int or self.aligned_step < 0):
            raise SelectionError(ac, "aligned_step must be >= 0.")

    def to_payload(self) -> dict[str, Any]:
        return {
            "annotation_id": self.annotation_id,
            "frame_id": self.frame_id,
            "step": self.step,
            "label": self.label,
            "note": self.note,
            "producer_ref": self.producer_ref.to_payload(),
            "aligned_step": self.aligned_step,
            "counterexample_ref": self.counterexample_ref.to_payload() if self.counterexample_ref else None,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> FrameAnnotation:
        d = _chk_keys(
            payload,
            frozenset({"annotation_id", "frame_id", "step", "label", "note", "producer_ref"}),
            frozenset({"aligned_step", "counterexample_ref"}),
            "FrameAnnotation",
        )
        ce = ProducerRef.from_payload(d["counterexample_ref"]) if d.get("counterexample_ref") is not None else None
        return cls(
            d["annotation_id"], d["frame_id"], d["step"], d["label"], d["note"],
            ProducerRef.from_payload(d["producer_ref"]), d.get("aligned_step"), ce,
        )


def _validate_target(kind: PacketTargetKind, target: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(target, Mapping):
        raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "target must be an object.")
    if kind in (PacketTargetKind.COHORT, PacketTargetKind.INTERVAL, PacketTargetKind.TRACE_SPAN, PacketTargetKind.DIFF):
        try:
            out = parse_selection(target).to_payload()
        except CohortRefused as exc:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, exc.detail) from exc
        if out["kind"] != kind.value:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, f"Target kind mismatch for {kind.value}.")
        return out
    if kind is PacketTargetKind.EPISODE_PAIR:
        d = _chk_keys(target, frozenset({"episodes"}), frozenset({"aligned_step"}), "EpisodePairTarget")
        eps = d["episodes"]
        if not isinstance(eps, list) or len(eps) != 2 or len(set(eps)) != 2 or not all(isinstance(e, str) and e.strip() for e in eps):
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "episode_pair requires two distinct episode IDs.")
        aligned = d.get("aligned_step")
        if aligned is not None and (type(aligned) is not int or aligned < 0):
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "aligned_step must be >= 0.")
        return {"episodes": list(eps), "aligned_step": aligned}
    d = _chk_keys(target, frozenset({"frame_id", "step"}), frozenset({"region"}), "FrameTarget")
    _chk_str(d["frame_id"], "target.frame_id")
    if type(d["step"]) is not int or d["step"] < 0:
        raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "target.step must be >= 0.")
    return {"frame_id": d["frame_id"], "step": d["step"], **({"region": d["region"]} if "region" in d else {})}


@dataclass(frozen=True, slots=True)
class SharedSelectionPacket:
    """Revision-pinned selection packet shared across viewers and side agents."""

    format: str
    packet_id: str
    run_id: str
    source_id: str
    trial_id: str
    facet: str
    target_kind: PacketTargetKind
    target: Mapping[str, Any]
    producer_refs: tuple[ProducerRef, ...]
    annotations: tuple[FrameAnnotation, ...]
    time_anchor: TimeAnchor
    question: str
    requested_by: str
    wake_event_seqs: tuple[int, ...]
    keyboard_shortcut: str
    palette_action: str
    rex_block_id: str | None
    revision_sha256: str

    @classmethod
    def create(
        cls,
        *,
        packet_id: str,
        run_id: str,
        source_id: str,
        trial_id: str,
        facet: str,
        target_kind: PacketTargetKind,
        target: Mapping[str, Any],
        producer_refs: Sequence[ProducerRef],
        time_anchor: TimeAnchor,
        question: str,
        requested_by: str,
        wake_event_seqs: Sequence[int],
        annotations: Sequence[FrameAnnotation] = (),
        keyboard_shortcut: str = "Enter",
        palette_action: str = "selection.ask",
        rex_block_id: str | None = None,
    ) -> SharedSelectionPacket:
        for k, v in (
            ("packet_id", packet_id), ("run_id", run_id), ("source_id", source_id),
            ("trial_id", trial_id), ("facet", facet), ("requested_by", requested_by),
            ("keyboard_shortcut", keyboard_shortcut), ("palette_action", palette_action),
        ):
            _chk_str(v, k)
        if rex_block_id is not None:
            _chk_str(rex_block_id, "rex_block_id")
        if not isinstance(question, str) or not question.strip() or len(question.encode("utf-8")) > LIMITS.user_message_bytes_max:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "Question exceeds user_message_bytes_max or is empty.")
        if not producer_refs or len(producer_refs) > LIMITS.sim_output_evidence_refs_max or len({r.identity() for r in producer_refs}) != len(producer_refs):
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "Packet requires unique, bounded producer_refs.")
        if len(annotations) > LIMITS.sim_output_evidence_refs_max:
            raise SelectionError(SelectionRefusalCode.ANNOTATION_INVALID, "Too many frame annotations.")
        norm_target = _validate_target(target_kind, target)
        refs = tuple(sorted(producer_refs, key=lambda r: r.identity()))
        anns = tuple(annotations)
        wakes = _chk_seqs(wake_event_seqs, "wake_event_seqs")
        body = {
            "format": PACKET_FORMAT, "packet_id": packet_id, "run_id": run_id,
            "source_id": source_id, "trial_id": trial_id, "facet": facet,
            "target_kind": target_kind.value, "target": norm_target,
            "producer_refs": [r.to_payload() for r in refs],
            "annotations": [a.to_payload() for a in anns],
            "time_anchor": time_anchor.to_payload(), "question": question,
            "requested_by": requested_by, "wake_event_seqs": list(wakes),
            "keyboard_shortcut": keyboard_shortcut, "palette_action": palette_action,
            "rex_block_id": rex_block_id,
        }
        return cls(
            PACKET_FORMAT, packet_id, run_id, source_id, trial_id, facet, target_kind,
            copy.deepcopy(norm_target), refs, anns, time_anchor, question, requested_by,
            wakes, keyboard_shortcut, palette_action, rex_block_id, canonical_digest(body),
        )

    def _clone(self, *, time_anchor: TimeAnchor | None = None, annotations: Sequence[FrameAnnotation] | None = None) -> SharedSelectionPacket:
        return SharedSelectionPacket.create(
            packet_id=self.packet_id, run_id=self.run_id, source_id=self.source_id,
            trial_id=self.trial_id, facet=self.facet, target_kind=self.target_kind,
            target=self.target, producer_refs=self.producer_refs,
            time_anchor=self.time_anchor if time_anchor is None else time_anchor,
            question=self.question, requested_by=self.requested_by,
            wake_event_seqs=self.wake_event_seqs,
            annotations=self.annotations if annotations is None else annotations,
            keyboard_shortcut=self.keyboard_shortcut, palette_action=self.palette_action,
            rex_block_id=self.rex_block_id,
        )

    def advance_live_pointer(self, new_seq: int, *, step: int | None = None) -> SharedSelectionPacket:
        """Advance cursor only when explicitly following; pinned packets stay byte-identical."""
        try:
            updated = self.time_anchor.advance(new_seq, step=step)
        except CohortRefused as exc:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, exc.detail) from exc
        return self if updated == self.time_anchor else self._clone(time_anchor=updated)

    def with_annotation(self, annotation: FrameAnnotation) -> SharedSelectionPacket:
        return self._clone(annotations=(*self.annotations, annotation))

    def to_payload(self) -> dict[str, Any]:
        return {
            "format": self.format, "packet_id": self.packet_id, "run_id": self.run_id,
            "source_id": self.source_id, "trial_id": self.trial_id, "facet": self.facet,
            "target_kind": self.target_kind.value, "target": copy.deepcopy(dict(self.target)),
            "producer_refs": [r.to_payload() for r in self.producer_refs],
            "annotations": [a.to_payload() for a in self.annotations],
            "time_anchor": self.time_anchor.to_payload(), "question": self.question,
            "requested_by": self.requested_by, "wake_event_seqs": list(self.wake_event_seqs),
            "keyboard_shortcut": self.keyboard_shortcut, "palette_action": self.palette_action,
            "rex_block_id": self.rex_block_id, "revision_sha256": self.revision_sha256,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> SharedSelectionPacket:
        d = _chk_keys(
            payload,
            frozenset({
                "format", "packet_id", "run_id", "source_id", "trial_id", "facet",
                "target_kind", "target", "producer_refs", "annotations", "time_anchor",
                "question", "requested_by", "wake_event_seqs", "keyboard_shortcut",
                "palette_action", "rex_block_id", "revision_sha256",
            }),
            label="SharedSelectionPacket",
        )
        if d["format"] != PACKET_FORMAT:
            raise SelectionError(SelectionRefusalCode.REVISION_MISMATCH, f"Unsupported format {d['format']!r}.")
        claimed = _chk_sha(d["revision_sha256"], "revision_sha256")
        if canonical_digest({k: v for k, v in d.items() if k != "revision_sha256"}) != claimed:
            raise SelectionError(SelectionRefusalCode.REVISION_MISMATCH, "Selection packet digest mismatch.")
        rebuilt = cls.create(
            packet_id=d["packet_id"], run_id=d["run_id"], source_id=d["source_id"],
            trial_id=d["trial_id"], facet=d["facet"], target_kind=PacketTargetKind(d["target_kind"]),
            target=d["target"], producer_refs=[ProducerRef.from_payload(r) for r in d["producer_refs"]],
            time_anchor=TimeAnchor.from_payload(d["time_anchor"]), question=d["question"],
            requested_by=d["requested_by"], wake_event_seqs=d["wake_event_seqs"],
            annotations=[FrameAnnotation.from_payload(a) for a in d["annotations"]],
            keyboard_shortcut=d["keyboard_shortcut"], palette_action=d["palette_action"],
            rex_block_id=d["rex_block_id"],
        )
        if rebuilt.revision_sha256 != claimed:
            raise SelectionError(SelectionRefusalCode.REVISION_MISMATCH, "Non-canonical selection packet ordering.")
        return rebuilt


class SuggestionUrgency(StrEnum):
    HEALTHY_CONTROL = "healthy_control"
    DECISION_NEEDED = "decision_needed"


@dataclass(frozen=True, slots=True)
class AgentSuggestion:
    suggestion_id: str
    agent_role: str
    title: str
    reason: str
    urgency: SuggestionUrgency
    evidence_refs: tuple[ProducerRef, ...]
    counterexample_ref: ProducerRef | None = None
    staging_slot: str = "side"

    def __post_init__(self) -> None:
        _chk_str(self.suggestion_id, "suggestion_id")
        _chk_str(self.agent_role, "agent_role")
        _chk_str(self.title, "title", LIMITS.notice_title_chars)
        _chk_str(self.reason, "reason", LIMITS.user_message_bytes_max)
        _chk_str(self.staging_slot, "staging_slot")
        if not self.evidence_refs:
            raise SelectionError(SelectionRefusalCode.MISSING_CITATION, "Suggestion requires >= 1 evidence_ref.")


@dataclass(frozen=True, slots=True)
class PendingDecisionGroup:
    group_id: str
    topic: str
    attention_reason: str
    suggestions: tuple[AgentSuggestion, ...]
    evidence_refs: tuple[ProducerRef, ...]
    interrupts_owner: bool
    revision_sha256: str


def group_manager_suggestions(
    group_id: str,
    topic: str,
    suggestions: Sequence[AgentSuggestion],
    *,
    authoritative_records: Mapping[str, str] | None = None,
) -> PendingDecisionGroup | None:
    """Group competing suggestions into one pending decision; healthy controls return None."""
    _chk_str(group_id, "group_id")
    _chk_str(topic, "topic", LIMITS.notice_title_chars)
    if len(suggestions) > LIMITS.rex_pick_choices_max:
        raise SelectionError(SelectionRefusalCode.DECISION_GROUP_INVALID, "Too many suggestions.")
    if authoritative_records is not None:
        for sug in suggestions:
            for ref in sug.evidence_refs:
                _verify_ref(ref, authoritative_records)
            if sug.counterexample_ref is not None:
                _verify_ref(sug.counterexample_ref, authoritative_records)
    actionable = tuple(
        sorted((s for s in suggestions if s.urgency is SuggestionUrgency.DECISION_NEEDED), key=lambda s: s.suggestion_id)
    )
    if not actionable:
        return None
    refs_map = {ref.identity(): ref for s in actionable for ref in s.evidence_refs}
    refs = tuple(refs_map[k] for k in sorted(refs_map))
    reason = "; ".join(f"{s.agent_role}: {s.reason}" for s in actionable)
    rev = canonical_digest({
        "g": group_id, "t": topic, "r": reason,
        "s": [s.suggestion_id for s in actionable], "refs": [r.to_payload() for r in refs],
    })
    return PendingDecisionGroup(group_id, topic, reason, actionable, refs, True, rev)


class WalkthroughAction(StrEnum):
    NEXT = "next"
    BACK = "back"
    STOP = "stop"
    RETURN_TO_DRAFT = "return_to_draft"
    PIN = "pin"
    REJECT = "reject"


class WalkthroughStatus(StrEnum):
    ACTIVE = "active"
    STOPPED = "stopped"
    RETURNED_TO_DRAFT = "returned_to_draft"
    PINNED = "pinned"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class WalkthroughStep:
    step_id: str
    title: str
    statement: str
    evidence_refs: tuple[ProducerRef, ...]
    target_block_id: str | None = None
    aligned_step: int | None = None
    is_inferred: bool = False
    counterexample_ref: ProducerRef | None = None

    def __post_init__(self) -> None:
        wc = SelectionRefusalCode.WALKTHROUGH_INVALID
        _chk_str(self.step_id, "step_id", code=wc)
        _chk_str(self.title, "title", LIMITS.notice_title_chars, code=wc)
        _chk_str(self.statement, "statement", LIMITS.user_message_bytes_max, code=wc)
        if not self.evidence_refs:
            raise SelectionError(wc, "Walkthrough step must cite producer evidence.")


@dataclass(frozen=True, slots=True)
class GuidedWalkthrough:
    walkthrough_id: str
    steps: tuple[WalkthroughStep, ...]
    index: int = 0
    status: WalkthroughStatus = WalkthroughStatus.ACTIVE
    rejection_reason: str | None = None

    def __post_init__(self) -> None:
        wc = SelectionRefusalCode.WALKTHROUGH_INVALID
        _chk_str(self.walkthrough_id, "walkthrough_id", code=wc)
        if not self.steps or len(self.steps) > LIMITS.activity_group_tools_max:
            raise SelectionError(wc, "Walkthrough steps out of bounds.")
        if type(self.index) is not int or not (0 <= self.index < len(self.steps)):
            raise SelectionError(wc, "Walkthrough index out of range.")

    @property
    def current(self) -> WalkthroughStep:
        return self.steps[self.index]

    def transition(self, action: WalkthroughAction, *, reason: str | None = None) -> GuidedWalkthrough:
        if action is WalkthroughAction.NEXT:
            return GuidedWalkthrough(self.walkthrough_id, self.steps, min(len(self.steps) - 1, self.index + 1), WalkthroughStatus.ACTIVE)
        if action is WalkthroughAction.BACK:
            return GuidedWalkthrough(self.walkthrough_id, self.steps, max(0, self.index - 1), WalkthroughStatus.ACTIVE)
        if action is WalkthroughAction.REJECT:
            _chk_str(reason, "rejection_reason", LIMITS.notice_title_chars, code=SelectionRefusalCode.WALKTHROUGH_INVALID)
            return GuidedWalkthrough(self.walkthrough_id, self.steps, self.index, WalkthroughStatus.REJECTED, reason)
        status_map = {
            WalkthroughAction.STOP: WalkthroughStatus.STOPPED,
            WalkthroughAction.RETURN_TO_DRAFT: WalkthroughStatus.RETURNED_TO_DRAFT,
            WalkthroughAction.PIN: WalkthroughStatus.PINNED,
        }
        return GuidedWalkthrough(self.walkthrough_id, self.steps, self.index, status_map[action])


class ClaimKind(StrEnum):
    DIRECT = "direct"
    AGGREGATE = "aggregate"
    INFERRED = "inferred"


@dataclass(frozen=True, slots=True)
class ProvenanceClaim:
    claim_id: str
    statement: str
    kind: ClaimKind
    citations: tuple[ProducerRef, ...]
    inferred: bool
    supports_link: str = ""

    def __post_init__(self) -> None:
        _chk_str(self.claim_id, "claim_id")
        _chk_str(self.statement, "statement", LIMITS.user_message_bytes_max)
        if type(self.inferred) is not bool:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "claim.inferred must be boolean.")


@dataclass(frozen=True, slots=True)
class ProvenanceAnswer:
    question: str
    requested_by: str
    wake_event_seqs: tuple[int, ...]
    selection_revision_sha256: str
    claims: tuple[ProvenanceClaim, ...]
    counterexample: ProducerRef | None = None


def validate_provenance_answer(
    answer: ProvenanceAnswer,
    authoritative_records: Mapping[str, str],
    *,
    expected_selection_revision: str | None = None,
) -> dict[str, Any]:
    """Fail closed on bare aggregates, missing citations, unmarked inferences, or forged upstream refs."""
    _chk_str(answer.question, "answer.question", LIMITS.user_message_bytes_max)
    _chk_str(answer.requested_by, "answer.requested_by")
    wakes = _chk_seqs(answer.wake_event_seqs, "answer.wake_event_seqs")
    sel_rev = _chk_sha(answer.selection_revision_sha256, "answer.selection_revision_sha256")
    if expected_selection_revision is not None and sel_rev != expected_selection_revision:
        raise SelectionError(SelectionRefusalCode.REVISION_MISMATCH, "Answer cites a different selection revision.")
    if not answer.claims:
        raise SelectionError(SelectionRefusalCode.MISSING_CITATION, "Provenance answer requires >= 1 claim.")
    cited: list[str] = []
    inferred_ids: list[str] = []
    for claim in answer.claims:
        if (claim.kind is ClaimKind.INFERRED) != claim.inferred and claim.kind is not ClaimKind.AGGREGATE:
            raise SelectionError(SelectionRefusalCode.INFERENCE_UNMARKED, f"Claim {claim.claim_id!r} inference flag mismatches kind.")
        if not claim.citations:
            err = (
                SelectionRefusalCode.UNGROUNDED_AGGREGATE
                if (claim.kind is ClaimKind.AGGREGATE or _AGGREGATE_HINT_RE.search(claim.statement))
                else SelectionRefusalCode.MISSING_CITATION
            )
            raise SelectionError(err, f"Claim {claim.claim_id!r} omits required producer citations.")
        for ref in claim.citations:
            _verify_ref(ref, authoritative_records)
            cited.append(ref.record_id)
        if claim.inferred:
            inferred_ids.append(claim.claim_id)
    if answer.counterexample is not None:
        _verify_ref(answer.counterexample, authoritative_records)
        cited.append(answer.counterexample.record_id)
    out: dict[str, Any] = {
        "verified": True,
        "requested_by": answer.requested_by,
        "wake_event_seqs": list(wakes),
        "selection_revision_sha256": sel_rev,
        "cited_record_ids": sorted(set(cited)),
        "inferred_claim_ids": sorted(inferred_ids),
        "has_counterexample": answer.counterexample is not None,
    }
    out["answer_digest_sha256"] = canonical_digest(out)
    return out


class ViewerAccess(StrEnum):
    OWNER = "owner"
    READ_ONLY = "read_only"


@dataclass(frozen=True, slots=True)
class ViewerLease:
    viewer_id: str
    session_id: str
    access: ViewerAccess
    issued_at_seq: int
    expires_at_seq: int
    lease_token_sha256: str


class ViewerSessionHub:
    """Enforces scoped viewer_id leases, 2-session isolation, and read-only mutation refusal."""

    def __init__(self) -> None:
        self._leases: dict[str, ViewerLease] = {}
        self._selections: dict[str, SharedSelectionPacket] = {}
        self._local_states: dict[str, ViewerLocalState] = {}

    def grant_lease(
        self,
        viewer_id: str,
        session_id: str,
        access: ViewerAccess,
        *,
        issued_at_seq: int,
        ttl_seqs: int = LIMITS.rex_selection_expiry_seconds,
    ) -> tuple[ViewerLease, str]:
        _chk_str(viewer_id, "viewer_id")
        _chk_str(session_id, "session_id")
        if type(issued_at_seq) is not int or issued_at_seq < 0 or type(ttl_seqs) is not int or ttl_seqs <= 0:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "Invalid lease sequence bounds.")
        raw = token_hex(LIMITS.plugin_host_mounts_max)
        token_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        lease = ViewerLease(viewer_id, session_id, access, issued_at_seq, issued_at_seq + ttl_seqs, token_sha)
        self._leases[viewer_id] = lease
        return lease, raw

    def _auth(self, viewer_id: str, token: str, *, current_seq: int, session_id: str | None = None) -> ViewerLease:
        lease = self._leases.get(viewer_id)
        if lease is None or not isinstance(token, str):
            raise SelectionError(SelectionRefusalCode.VIEWER_UNKNOWN, f"Unauthorized viewer lease {viewer_id!r}.")
        token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(lease.lease_token_sha256, token_sha):
            raise SelectionError(SelectionRefusalCode.VIEWER_UNKNOWN, f"Invalid token for viewer {viewer_id!r}.")
        if type(current_seq) is not int or current_seq >= lease.expires_at_seq:
            raise SelectionError(SelectionRefusalCode.VIEWER_LEASE_EXPIRED, f"Lease expired for {viewer_id!r}.")
        if session_id is not None and session_id != lease.session_id:
            raise SelectionError(SelectionRefusalCode.VIEWER_CROSS_SESSION, "Cross-session viewer access refused.")
        return lease

    def set_selection(
        self,
        viewer_id: str,
        token: str,
        packet: SharedSelectionPacket,
        *,
        current_seq: int,
        session_id: str | None = None,
    ) -> SharedSelectionPacket:
        lease = self._auth(viewer_id, token, current_seq=current_seq, session_id=session_id)
        if lease.access is not ViewerAccess.OWNER:
            raise SelectionError(SelectionRefusalCode.VIEWER_READ_ONLY, f"Read-only viewer {viewer_id!r} cannot mutate selection.")
        stored = SharedSelectionPacket.from_payload(packet.to_payload())
        self._selections[lease.session_id] = stored
        return SharedSelectionPacket.from_payload(stored.to_payload())

    def add_annotation(
        self,
        viewer_id: str,
        token: str,
        annotation: FrameAnnotation,
        *,
        current_seq: int,
    ) -> SharedSelectionPacket:
        lease = self._auth(viewer_id, token, current_seq=current_seq)
        if lease.access is not ViewerAccess.OWNER:
            raise SelectionError(SelectionRefusalCode.VIEWER_READ_ONLY, f"Read-only viewer {viewer_id!r} cannot annotate.")
        existing = self._selections.get(lease.session_id)
        if existing is None:
            raise SelectionError(SelectionRefusalCode.INVALID_PACKET, "No owner selection pinned for this session.")
        updated = existing.with_annotation(annotation)
        self._selections[lease.session_id] = updated
        return SharedSelectionPacket.from_payload(updated.to_payload())

    def get_selection(
        self,
        viewer_id: str,
        token: str,
        *,
        current_seq: int,
        session_id: str | None = None,
    ) -> SharedSelectionPacket | None:
        lease = self._auth(viewer_id, token, current_seq=current_seq, session_id=session_id)
        stored = self._selections.get(lease.session_id)
        return None if stored is None else SharedSelectionPacket.from_payload(stored.to_payload())

    def update_local_state(
        self,
        viewer_id: str,
        token: str,
        state: ViewerLocalState,
        *,
        current_seq: int,
    ) -> ViewerLocalState:
        self._auth(viewer_id, token, current_seq=current_seq)
        if state.viewer_id != viewer_id:
            raise SelectionError(SelectionRefusalCode.VIEWER_CROSS_SESSION, "Cannot modify another viewer's local state.")
        self._local_states[viewer_id] = state
        return state

    def get_local_state(self, viewer_id: str, token: str, *, current_seq: int) -> ViewerLocalState | None:
        self._auth(viewer_id, token, current_seq=current_seq)
        return self._local_states.get(viewer_id)
