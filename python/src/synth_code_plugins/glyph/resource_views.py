"""Declarative Glyph TUI and Rex resource, approval, and dispute views (SYN-6502).

Renders compact strips and expandable inspectors at 48, 80, and 96+ columns using
plain text and native ``StyledLine`` outputs with zero core renderer changes.
Strictly read-only: initiates zero charges, compute, or approval replays.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from typing import Any

from synth_code.cells import wrap_cells
from synth_code.resource_dispute import (
    AdvisorReviewRef,
    AlertChannel,
    ApprovalCapDecision,
    ApprovalDisposition,
    DisputeErrorCode,
    DisputeResolution,
    DisputeState,
    DisputeTargetKind,
    ExternalRefKind,
    ExternalTicketRef,
    ProjectScope,
    ProviderReplyRecord,
    ProviderSettlementRecord,
    ResourceDispute,
    ResourceDisputeError,
    ScopedMeter,
    SettlementAuthority,
    WorkloadKind,
    _canon,
    _each,
    _enum,
    _err,
    _ident,
    _int,
    _short,
    _StrictRecord,
    _utc,
    filter_scoped_meters,
    format_usd_micros,
)
from synth_code.view import fit_cells
from synth_code.views import Pill, Style, StyledLine
from synth_code.views.primitives import RenderContext, render_content, tier_width

__all__ = [
    "DEFAULT_WIDTHS", "REPLAY_FRAME_SCHEMA", "RESOURCE_SNAPSHOT_SCHEMA", "SEVEN_REPLAY_STATES",
    "HeadlessResourceFacts", "ParityReport", "ResourceReplayState", "ResourceViewRender",
    "ResourceViewSnapshot", "RexResourceFrame", "apply_replay_update",
    "build_seven_state_replay_fixtures", "extract_headless_facts", "project_rex_resource_frame",
    "reattach_snapshot", "render_dispute_inspector", "render_resource_evidence",
    "render_resource_spec", "render_resource_view", "render_resource_widget",
    "replay_seven_states", "verify_headless_glyph_parity",
]

RESOURCE_SNAPSHOT_SCHEMA = "synth.resource-view-snapshot.v1"
REPLAY_FRAME_SCHEMA = "synth.resource-replay-frame.v1"
DEFAULT_WIDTHS: tuple[int, ...] = (48, 80, 96)
_STANDARD_COLUMNS = 80
_WIDE_COLUMNS = 96
_ANSI_CHARS = ("\x1b", "\x9b", "\x9d")


class ResourceReplayState(StrEnum):
    QUEUED = "queued"
    APPROVAL_REQUIRED = "approval_required"
    STALE = "stale"
    DENIED = "denied"
    OVER_BUDGET = "over_budget"
    INVESTIGATING_DISPUTE = "investigating_dispute"
    SETTLED = "settled"
_ACTION_WARN_STATES = frozenset({
    ResourceReplayState.APPROVAL_REQUIRED,
    ResourceReplayState.OVER_BUDGET,
    ResourceReplayState.INVESTIGATING_DISPUTE,
})

SEVEN_REPLAY_STATES: tuple[ResourceReplayState, ...] = (
    ResourceReplayState.QUEUED,
    ResourceReplayState.APPROVAL_REQUIRED,
    ResourceReplayState.STALE,
    ResourceReplayState.DENIED,
    ResourceReplayState.OVER_BUDGET,
    ResourceReplayState.INVESTIGATING_DISPUTE,
    ResourceReplayState.SETTLED,
)

_STATE_BADGES: Mapping[ResourceReplayState, tuple[str, Style]] = {
    ResourceReplayState.QUEUED: ("[QUEUED]", Style.MUTED),
    ResourceReplayState.APPROVAL_REQUIRED: ("[APPROVAL]", Style.WARNING),
    ResourceReplayState.STALE: ("[STALE]", Style.WARNING),
    ResourceReplayState.DENIED: ("[DENIED]", Style.ERROR),
    ResourceReplayState.OVER_BUDGET: ("[OVER BUDGET]", Style.ERROR),
    ResourceReplayState.INVESTIGATING_DISPUTE: ("[DISPUTE]", Style.WARNING),
    ResourceReplayState.SETTLED: ("[SETTLED]", Style.ADDED),
}

_DISPUTE_BADGES: Mapping[DisputeState, tuple[str, Style]] = {
    DisputeState.OPEN: ("[OPEN]", Style.WARNING),
    DisputeState.UNDER_REVIEW: ("[UNDER REVIEW]", Style.WARNING),
    DisputeState.PROVIDER_REPLY_RECORDED: ("[REPLY RECORDED]", Style.WARNING),
    DisputeState.RESOLVED_ADJUSTED: ("[RESOLVED ADJUSTED]", Style.ADDED),
    DisputeState.RESOLVED_UPHELD: ("[RESOLVED UPHELD]", Style.NORMAL),
    DisputeState.SUPERSEDED: ("[SUPERSEDED]", Style.MUTED),
    DisputeState.WITHDRAWN: ("[WITHDRAWN]", Style.MUTED),
}

_AUTHORITY_BADGES: Mapping[SettlementAuthority, tuple[str, Style]] = {
    SettlementAuthority.NONE: ("[NO REPLY]", Style.MUTED),
    SettlementAuthority.RECORDED_REPLY: ("[UNSETTLED REPLY]", Style.WARNING),
    SettlementAuthority.AUTHORITATIVE_LEDGER: ("[SETTLED LEDGER]", Style.ADDED),
}


@dataclass(frozen=True, slots=True)
class ResourceViewSnapshot(_StrictRecord):
    """Source-qualified Glyph resource view snapshot supporting 7-state replay."""

    schema: str
    scope: ProjectScope
    run_id: str
    job_id: str
    workload: WorkloadKind
    provider_capability: str
    replay_state: ResourceReplayState
    seq: int
    decisive_limit: str
    available_action: str
    selected_trial_id: str | None = None
    selected_decision_id: str | None = None
    approval_custody_id: str | None = None
    approval_replayed: bool = False
    queued_seconds: int | None = None
    capacity_holder: str | None = None
    stop_cause: str | None = None
    reset_at_utc: str | None = None
    active_allocation: str | None = None
    outstanding_usd_micros: int | None = None
    confirmed_usd_micros: int | None = None
    cap_usd_micros: int | None = None
    spend_unavailable_reason: str | None = None
    receipt_id: str | None = None
    receipt_source: str | None = None
    approval_decision: ApprovalCapDecision | None = None
    meters: tuple[ScopedMeter, ...] = ()
    disputes: tuple[ResourceDispute, ...] = ()
    candidate_id: str | None = None
    evaluator_feedback_ref: str | None = None
    worker_id: str | None = None
    experiment_id: str | None = None
    observed_only: bool = False
    alert_channel: AlertChannel = AlertChannel.SLTOP

    def __post_init__(self) -> None:
        if self.schema != RESOURCE_SNAPSHOT_SCHEMA:
            raise _err(DisputeErrorCode.INVALID_SCHEMA, f"expected {RESOURCE_SNAPSHOT_SCHEMA}")
        if not isinstance(self.scope, ProjectScope):
            raise _err(DisputeErrorCode.INVALID_FIELD, "snapshot.scope must be ProjectScope")
        _each(self, "snapshot", _ident, "run_id", "job_id")
        _enum(WorkloadKind, self.workload, "snapshot.workload")
        _enum(ResourceReplayState, self.replay_state, "snapshot.replay_state")
        _enum(AlertChannel, self.alert_channel, "snapshot.alert_channel")
        _int(self.seq, "snapshot.seq")
        _each(self, "snapshot", _short, "provider_capability", "decisive_limit", "available_action")
        _each(self, "snapshot", _int, "queued_seconds", "outstanding_usd_micros", "confirmed_usd_micros", "cap_usd_micros", optional=True)
        _each(self, "snapshot", _utc, "reset_at_utc", optional=True)
        _each(self, "snapshot", _short, "selected_trial_id", "selected_decision_id", "approval_custody_id", "capacity_holder", "stop_cause", "active_allocation", "spend_unavailable_reason", "receipt_id", "receipt_source", "candidate_id", "evaluator_feedback_ref", "worker_id", "experiment_id", optional=True)
        if type(self.approval_replayed) is not bool or type(self.observed_only) is not bool:
            raise _err(DisputeErrorCode.INVALID_FIELD, "boolean flag must be exact bool")

    def scoped_disputes(self) -> tuple[tuple[ResourceDispute, ...], tuple[str, ...]]:
        return (
            tuple(d for d in self.disputes if d.scope.matches(self.scope)),
            tuple(d.dispute_id for d in self.disputes if not d.scope.matches(self.scope)),
        )

    def scoped_meters(self) -> tuple[tuple[ScopedMeter, ...], tuple[str, ...]]:
        return filter_scoped_meters(self.meters, self.scope)

    def digest_sha256(self) -> str:
        return hashlib.sha256(_canon(self.to_dict()).encode("utf-8")).hexdigest()


def apply_replay_update(current: ResourceViewSnapshot, incoming: ResourceViewSnapshot) -> tuple[ResourceViewSnapshot, str]:
    """Apply update preserving selection, receipt, and approval custody on delayed/duplicate frames."""
    if not current.scope.matches(incoming.scope):
        raise _err(DisputeErrorCode.SCOPE_MISMATCH, "cross-project replay update refused")
    if incoming.run_id != current.run_id:
        raise _err(DisputeErrorCode.INVALID_FIELD, "replay update run_id mismatch")
    if incoming.seq < current.seq:
        return current, "ignored_delayed"
    if incoming.seq == current.seq:
        if incoming.receipt_id != current.receipt_id or incoming.replay_state is not current.replay_state:
            raise _err(DisputeErrorCode.DUPLICATE_EVENT, f"conflicting replay frame at seq={incoming.seq}")
        return current, "ignored_duplicate"
    return replace(
        incoming,
        selected_trial_id=incoming.selected_trial_id or current.selected_trial_id,
        selected_decision_id=incoming.selected_decision_id or current.selected_decision_id,
        approval_custody_id=incoming.approval_custody_id or current.approval_custody_id,
        receipt_id=incoming.receipt_id or current.receipt_id,
        approval_replayed=False,
    ), "applied"


def reattach_snapshot(snapshot: ResourceViewSnapshot, *, expected_scope: ProjectScope, expected_run_id: str) -> ResourceViewSnapshot:
    """Reattach read-only to the same run, trial, and decision without replaying approval."""
    if not snapshot.scope.matches(expected_scope):
        raise _err(DisputeErrorCode.SCOPE_MISMATCH, "reattach scope mismatch")
    if snapshot.run_id != expected_run_id:
        raise _err(DisputeErrorCode.INVALID_FIELD, "reattach run_id mismatch")
    return replace(snapshot, approval_replayed=False)


@dataclass(frozen=True, slots=True)
class HeadlessResourceFacts:
    """Canonical headless facts verified identically against TUI and Rex views."""

    run_id: str
    job_id: str
    workload: str
    replay_state: str
    state_badge: str
    decisive_limit: str
    stop_cause: str | None
    available_action: str
    selected_trial_id: str | None
    selected_decision_id: str | None
    approval_custody_id: str | None
    receipt_id: str | None
    confirmed_text: str
    outstanding_text: str
    cap_text: str
    included_meter_ids: tuple[str, ...]
    excluded_foreign_meter_count: int
    dispute_ids: tuple[str, ...]
    dispute_states: tuple[str, ...]
    resolution_decision_ids: tuple[str, ...]
    excluded_foreign_dispute_count: int
    charges_initiated: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ResourceViewRender:
    width: int
    tier: str
    compact: bool
    monochrome: bool
    styled_lines: tuple[StyledLine, ...]
    plain_lines: tuple[str, ...]
    headless_facts: HeadlessResourceFacts
    digest_sha256: str
    charges_initiated: int = 0


@dataclass(frozen=True, slots=True)
class RexResourceFrame:
    schema: str
    width: int
    tier: str
    run_id: str
    replay_state: str
    state_badge: str
    decisive_limit: str
    available_action: str
    selected_key: str | None
    rows: tuple[dict[str, Any], ...]
    facts: HeadlessResourceFacts
    digest_sha256: str
    charges_initiated: int = 0


@dataclass(frozen=True, slots=True)
class ParityReport:
    ok: bool
    widths: tuple[int, ...]
    run_id: str
    replay_state: str
    violations: tuple[str, ...]
    charges_initiated: int = 0


def _tier_name(columns: int) -> str:
    return "96" if columns >= _WIDE_COLUMNS else "80" if columns >= _STANDARD_COLUMNS else "48"


def _mono(style: Style, monochrome: bool) -> Style:
    return (Style.SELECTED if style is Style.SELECTED else Style.NORMAL) if monochrome else style


def _wrap(line: StyledLine, columns: int, *, monochrome: bool = False) -> Iterator[StyledLine]:
    if columns < 1:
        raise ResourceDisputeError(DisputeErrorCode.INVALID_FIELD, "columns must be >= 1")
    style = _mono(line.style, monochrome)
    if fit_cells(line.text, columns) == line.text:
        yield StyledLine(line.text, style, line.key)
        return
    emitted = False
    if " · " in line.text:
        row = ""
        for field in line.text.split(" · "):
            for part in wrap_cells(field, columns):
                packed = f"{row} · {part}" if row else part
                if fit_cells(packed, columns) == packed:
                    row = packed
                    continue
                if row:
                    yield StyledLine(row, style, line.key if not emitted else None)
                    emitted = True
                row = part
        if row:
            yield StyledLine(row, style, line.key if not emitted else None)
        return
    for index, part in enumerate(wrap_cells(line.text, columns)):
        yield StyledLine(part, style, line.key if index == 0 else None)


def _fmt_dur(seconds: int | None) -> str:
    if seconds is None:
        return "Unavailable"
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60}m"
    return f"{seconds // 60}m{seconds % 60}s" if seconds >= 60 else f"{seconds}s"


def _fmt_bps(score_bps: int | None, reason: str | None) -> str:
    if score_bps is None:
        return f"Unavailable ({reason})" if reason else "Unavailable"
    whole, frac = divmod(score_bps, 100)
    return f"{whole}.{frac:02d}%"


def _fmt_meter(meter: ScopedMeter) -> StyledLine:
    if meter.source == "in_doubt":
        return StyledLine(f"{meter.name} [IN DOUBT] ({meter.unit})", Style.WARNING, meter.meter_id)
    if meter.source == "unknown":
        return StyledLine(f"{meter.name} [UNKNOWN] ({meter.unit})", Style.WARNING, meter.meter_id)
    if meter.unit == "usd_micros":
        if meter.source == "unavailable" or meter.usd_micros is None:
            return StyledLine(f"{meter.name} {format_usd_micros(None, meter.unavailable_reason)}", Style.MUTED, meter.meter_id)
        val_text = format_usd_micros(meter.usd_micros)
        cap_text = f" / {format_usd_micros(meter.cap_usd_micros)}" if meter.cap_usd_micros is not None else ""
    else:
        if meter.source == "unavailable" or meter.measured_value is None:
            why = f" ({meter.unavailable_reason})" if meter.unavailable_reason else ""
            return StyledLine(f"{meter.name} Unavailable{why} ({meter.unit})", Style.MUTED, meter.meter_id)
        val_text = f"{meter.measured_value} {meter.unit}"
        cap_text = f" / {meter.cap_value} {meter.unit}" if meter.cap_value is not None else ""
    parts = [f"{meter.name} {val_text}{cap_text}", meter.source]
    if meter.reset_at_utc:
        parts.append(f"reset {meter.reset_at_utc}")
    if meter.receipt_id:
        parts.append(f"rcpt {meter.receipt_id}")
    return StyledLine(" · ".join(parts), Style.WARNING if meter.source == "estimate" else Style.NORMAL, meter.meter_id)


def extract_headless_facts(snapshot: ResourceViewSnapshot) -> HeadlessResourceFacts:
    """Compute canonical read-only resource facts with project scope isolation applied."""
    inc_meters, exc_meters = snapshot.scoped_meters()
    inc_disputes, exc_disputes = snapshot.scoped_disputes()
    badge, _ = _STATE_BADGES[snapshot.replay_state]
    decisions: list[str] = []
    for d in inc_disputes:
        decisions.append(d.original_decision_id)
        decisions.extend(r.superseding_decision_id for r in d.resolution_chain if r.superseding_decision_id)
    why = snapshot.spend_unavailable_reason
    return HeadlessResourceFacts(
        run_id=snapshot.run_id, job_id=snapshot.job_id, workload=snapshot.workload.value,
        replay_state=snapshot.replay_state.value, state_badge=badge,
        decisive_limit=snapshot.decisive_limit, stop_cause=snapshot.stop_cause,
        available_action=snapshot.available_action, selected_trial_id=snapshot.selected_trial_id,
        selected_decision_id=snapshot.selected_decision_id, approval_custody_id=snapshot.approval_custody_id,
        receipt_id=snapshot.receipt_id,
        confirmed_text=format_usd_micros(snapshot.confirmed_usd_micros, why),
        outstanding_text=format_usd_micros(snapshot.outstanding_usd_micros, why),
        cap_text=format_usd_micros(snapshot.cap_usd_micros, why),
        included_meter_ids=tuple(m.meter_id for m in inc_meters),
        excluded_foreign_meter_count=len(exc_meters),
        dispute_ids=tuple(d.dispute_id for d in inc_disputes),
        dispute_states=tuple(d.state.value for d in inc_disputes),
        resolution_decision_ids=tuple(decisions),
        excluded_foreign_dispute_count=len(exc_disputes),
        charges_initiated=0,
    )


def render_dispute_inspector(
    dispute: ResourceDispute, columns: int, *, expanded: bool = True,
    selected_key: str | None = None, monochrome: bool = False,
) -> list[StyledLine]:
    """Render one scoped dispute including settlement authority and superseding history."""
    badge, badge_style = _DISPUTE_BADGES[dispute.state]
    auth_badge, auth_style = _AUTHORITY_BADGES[dispute.settlement_authority]
    key_style = Style.SELECTED if selected_key == dispute.dispute_id else badge_style
    amount = format_usd_micros(dispute.disputed_usd_micros, dispute.unavailable_amount_reason)
    out: list[StyledLine] = []
    def emit(text: str, style: Style = Style.NORMAL, key: str | None = None) -> None:
        out.extend(_wrap(StyledLine(text, style, key), columns, monochrome=monochrome))

    emit(f"Dispute {dispute.dispute_id} {badge} · {dispute.target_kind.value} · {amount}", key_style, dispute.dispute_id)
    emit(f"Authority {auth_badge} · Orig {dispute.original_decision_id} · Rev {dispute.affected_revision_sha256[:12]}", auth_style)
    if not expanded:
        return out
    emit(f"Reason: {dispute.reason}")
    emit(f"Evidence: {', '.join(dispute.evidence_refs)}", Style.MUTED)
    for rep in dispute.provider_replies:
        adj = format_usd_micros(rep.stated_adjustment_usd_micros, "not_stated")
        emit(f"Reply {rep.reply_id} ({rep.provider_name}) [UNSETTLED REPLY] · stated {adj} · {rep.summary}", Style.WARNING, rep.reply_id)
    if dispute.provider_settlement is not None:
        st = dispute.provider_settlement
        emit(
            f"Settlement {st.settlement_id} [SETTLED LEDGER] · ledger {st.ledger_entry_id}"
            f" · settled {format_usd_micros(st.settled_usd_micros)} · adj {format_usd_micros(st.adjustment_usd_micros)}",
            Style.ADDED, st.settlement_id,
        )
    else:
        emit("Settled amount: Unavailable (awaiting_provider_ledger)", Style.MUTED)
    for rev in dispute.advisor_reviews:
        score = _fmt_bps(rev.score_basis_points, rev.unavailable_reason)
        emit(f"Advisor {rev.review_id} [ADVISORY] · {score} · {','.join(rev.context_sources)} · no compute authority", Style.MUTED, rev.review_id)
    for ext in dispute.external_refs:
        emit(f"Ref {ext.ref_id} ({ext.kind.value}) · context only", Style.MUTED, ext.ref_id)
    if dispute.resolution_chain:
        emit("Resolution chain", Style.HEADING)
        for res in dispute.resolution_chain:
            sup = f" -> {res.superseding_decision_id}" if res.superseding_decision_id else ""
            adj = f" · adj {format_usd_micros(res.adjusted_usd_micros)}" if res.adjusted_usd_micros is not None else ""
            emit(f"{res.resolution_id} [{res.target_state.value}] · {res.original_decision_id}{sup}{adj} · {res.owner_id}", Style.NORMAL, res.resolution_id)
    return out


def _approval_lines(
    dec: ApprovalCapDecision, columns: int, *, selected_key: str | None, monochrome: bool
) -> Iterator[StyledLine]:
    cap = format_usd_micros(dec.max_exposure_usd_micros, dec.unavailable_exposure_reason)
    st = Style.SELECTED if selected_key == dec.decision_id else Style.HEADING
    yield from _wrap(StyledLine(f"Approval {dec.decision_id} [{dec.disposition.value.upper()}] · cap {cap}", st, dec.decision_id), columns, monochrome=monochrome)
    yield from _wrap(StyledLine(f"Target {dec.target} · acct {dec.account} · route {dec.route}"), columns, monochrome=monochrome)
    eff = ", ".join(dec.material_side_effects) if dec.material_side_effects else "none"
    yield from _wrap(StyledLine(f"Shape {dec.resource_shape} · effects {eff} · exp {dec.expires_at_utc}"), columns, monochrome=monochrome)
    yield from _wrap(StyledLine(f"Approve: {dec.approval_meaning} · Deny: {dec.refusal_meaning}", Style.MUTED), columns, monochrome=monochrome)
    if dec.supersedes_decision_id is not None:
        yield from _wrap(StyledLine(f"Supersedes {dec.supersedes_decision_id}", Style.MUTED), columns, monochrome=monochrome)


def _linkage_lines(snap: ResourceViewSnapshot, columns: int, *, monochrome: bool) -> Iterator[StyledLine]:
    if snap.workload is WorkloadKind.GEPA:
        text = f"GEPA candidate {snap.candidate_id or 'Unavailable'} · feedback {snap.evaluator_feedback_ref or 'Unavailable'}"
    elif snap.workload in (WorkloadKind.AR_SINGLE, WorkloadKind.AR_SWARM):
        text = f"AR worker {snap.worker_id or 'Unavailable'} · experiment {snap.experiment_id or 'Unavailable'}"
    else:
        text = "Upstream gepa-ai · observed only"
    yield from _wrap(StyledLine(text, Style.MUTED), columns, monochrome=monochrome)


def render_resource_view(
    snapshot: ResourceViewSnapshot, columns: int, *, compact: bool = False,
    expanded: bool = False, selected_key: str | None = None,
    monochrome: bool = False, tier_columns: int | None = None,
) -> ResourceViewRender:
    """Render narrow/standard/wide (48/80/96+) resource view with zero side effects."""
    tier = _tier_name(columns if tier_columns is None else tier_columns)
    facts = extract_headless_facts(snapshot)
    badge, badge_style = _STATE_BADGES[snapshot.replay_state]
    lines: list[StyledLine] = []
    def emit(text: str, style: Style = Style.NORMAL, key: str | None = None) -> None:
        lines.extend(_wrap(StyledLine(text, style, key), columns, monochrome=monochrome))

    if compact:
        emit(f"{badge} · {snapshot.decisive_limit} · {snapshot.available_action}", badge_style, snapshot.run_id)
    else:
        emit(f"Resources · {snapshot.run_id} {badge}", badge_style, snapshot.run_id)
        emit(f"Limit: {snapshot.decisive_limit}")
        act_style = Style.WARNING if snapshot.replay_state in _ACTION_WARN_STATES else Style.NORMAL
        emit(f"Action: {snapshot.available_action}", act_style)
        if snapshot.stop_cause:
            emit(f"Stop: {snapshot.stop_cause}", Style.ERROR)
        if tier in ("80", "96") or expanded:
            emit(f"Provider: {snapshot.provider_capability} · workload {snapshot.workload.value}")
            emit(f"Spend confirmed {facts.confirmed_text} / cap {facts.cap_text} · pending {facts.outstanding_text}")
            if snapshot.queued_seconds is not None or snapshot.capacity_holder is not None:
                emit(f"Queue {_fmt_dur(snapshot.queued_seconds)} · holder {snapshot.capacity_holder or 'Unavailable'}", Style.MUTED)
            if snapshot.active_allocation is not None or snapshot.reset_at_utc is not None:
                reset = f" · reset {snapshot.reset_at_utc}" if snapshot.reset_at_utc else ""
                emit(f"Allocation {snapshot.active_allocation or 'none'}{reset}", Style.MUTED)
            sel = [p for p in (
                f"trial {snapshot.selected_trial_id}" if snapshot.selected_trial_id else None,
                f"decision {snapshot.selected_decision_id}" if snapshot.selected_decision_id else None,
                f"custody {snapshot.approval_custody_id}" if snapshot.approval_custody_id else None,
            ) if p]
            if sel:
                emit(" · ".join(sel), Style.MUTED)
            if snapshot.receipt_id is not None:
                emit(f"Receipt {snapshot.receipt_id} · source {snapshot.receipt_source or 'Unavailable'}", Style.MUTED, snapshot.receipt_id)
            inc_m, exc_m = snapshot.scoped_meters()
            if inc_m:
                emit("Meters", Style.HEADING)
                for meter in inc_m:
                    lines.extend(_wrap(_fmt_meter(meter), columns, monochrome=monochrome))
            if exc_m:
                emit(f"Foreign-project meters excluded: {len(exc_m)}", Style.MUTED)
        if tier == "96" or expanded:
            lines.extend(_linkage_lines(snapshot, columns, monochrome=monochrome))
            if snapshot.approval_decision is not None:
                lines.extend(_approval_lines(snapshot.approval_decision, columns, selected_key=selected_key, monochrome=monochrome))
        inc_d, exc_d = snapshot.scoped_disputes()
        if (tier in ("80", "96") or expanded) and inc_d:
            for dispute in inc_d:
                lines.extend(render_dispute_inspector(dispute, columns, expanded=(tier == "96" or expanded), selected_key=selected_key, monochrome=monochrome))
        if (tier in ("80", "96") or expanded) and exc_d:
            emit(f"Foreign-project disputes excluded: {len(exc_d)}", Style.MUTED)

    styled = tuple(lines)
    plain = tuple(line.text for line in styled)
    digest = hashlib.sha256(json.dumps(
        {"width": columns, "tier": tier, "compact": compact, "plain": plain, "facts": facts.to_dict()},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return ResourceViewRender(columns, tier, compact, monochrome, styled, plain, facts, digest, 0)


def project_rex_resource_frame(
    snapshot: ResourceViewSnapshot, columns: int, *, compact: bool = False,
    expanded: bool = False, selected_key: str | None = None,
) -> RexResourceFrame:
    """Project identical resource facts and rows for Rex surface rendering."""
    rendered = render_resource_view(snapshot, columns, compact=compact, expanded=expanded, selected_key=selected_key)
    rows = tuple({"text": line.text, "role": line.style.value, "key": line.key} for line in rendered.styled_lines)
    return RexResourceFrame(
        schema=REPLAY_FRAME_SCHEMA, width=columns, tier=rendered.tier, run_id=snapshot.run_id,
        replay_state=snapshot.replay_state.value, state_badge=rendered.headless_facts.state_badge,
        decisive_limit=snapshot.decisive_limit, available_action=snapshot.available_action,
        selected_key=selected_key or snapshot.selected_decision_id, rows=rows,
        facts=rendered.headless_facts, digest_sha256=rendered.digest_sha256, charges_initiated=0,
    )


def verify_headless_glyph_parity(
    snapshot: ResourceViewSnapshot, widths: Sequence[int] = DEFAULT_WIDTHS
) -> ParityReport:
    """Verify headless facts, TUI StyledLines, plain text, and Rex projection agree at all widths."""
    violations: list[str] = []
    facts = extract_headless_facts(snapshot)
    _, exc_meters = snapshot.scoped_meters()
    _, exc_disputes = snapshot.scoped_disputes()
    for width in widths:
        exp = width >= _WIDE_COLUMNS
        tui = render_resource_view(snapshot, width, expanded=exp)
        rex = project_rex_resource_frame(snapshot, width, expanded=exp)
        strip = render_resource_view(snapshot, width, compact=True)
        joined = " ".join(tui.plain_lines)
        collapsed = "".join(joined.split())
        if tui.headless_facts != facts or rex.facts != facts:
            violations.append(f"w={width}: headless facts mismatch")
        if tui.digest_sha256 != rex.digest_sha256:
            violations.append(f"w={width}: TUI vs Rex digest mismatch")
        if tui.charges_initiated != 0 or rex.charges_initiated != 0:
            violations.append(f"w={width}: non-zero charges initiated")
        for line in (*tui.styled_lines, *strip.styled_lines):
            if any(ch in line.text for ch in _ANSI_CHARS):
                violations.append(f"w={width}: raw ANSI escape detected")
            if fit_cells(line.text, width) != line.text:
                violations.append(f"w={width}: line exceeds width: {line.text!r}")
        for req in (facts.state_badge, snapshot.decisive_limit, snapshot.available_action):
            if req not in joined and "".join(req.split()) not in collapsed:
                violations.append(f"w={width}: missing required token {req!r}")
        if width >= _STANDARD_COLUMNS:
            if snapshot.confirmed_usd_micros is None and "Unavailable" not in joined:
                violations.append(f"w={width}: missing confirmed spend not shown as Unavailable")
            for token in (snapshot.selected_decision_id, snapshot.receipt_id):
                if token and token not in collapsed:
                    violations.append(f"w={width}: missing token {token}")
        for foreign_id in (*exc_meters, *exc_disputes):
            if foreign_id in joined:
                violations.append(f"w={width}: foreign scoped id leaked: {foreign_id}")
    return ParityReport(not violations, tuple(widths), snapshot.run_id, snapshot.replay_state.value, tuple(violations), 0)


def _snapshot_from_data(data: Mapping[str, Any]) -> ResourceViewSnapshot | None:
    raw = data.get("resource_view")
    if isinstance(raw, ResourceViewSnapshot):
        return raw
    return ResourceViewSnapshot.from_dict(raw) if isinstance(raw, Mapping) else None


def render_resource_spec(data: dict[str, Any], context: RenderContext, *, compact: bool) -> Iterator[StyledLine]:
    """Glyph ``specs.py`` hook for ``focus == 'resources'``."""
    snapshot = _snapshot_from_data(data)
    if snapshot is None:
        yield from _wrap(StyledLine("Resource state Unavailable", Style.MUTED), context.columns)
        return
    if compact:
        badge, role = _STATE_BADGES[snapshot.replay_state]
        pill = Pill(f"{badge} · {snapshot.decisive_limit}", snapshot.available_action)
        for idx, line in enumerate(render_content(pill, context)):
            yield from _wrap(StyledLine(line.text, role, snapshot.run_id) if idx == 0 else line, context.columns)
        return
    yield from render_resource_view(
        snapshot, context.columns, selected_key=context.selected_key, tier_columns=tier_width(context)
    ).styled_lines


def render_resource_widget(widget: str, data: dict[str, Any], context: RenderContext) -> Iterator[StyledLine]:
    """Glyph ``specs.py`` widget hook for ``resource-strip`` and ``dispute-ledger``."""
    snapshot = _snapshot_from_data(data)
    if snapshot is None:
        yield from _wrap(StyledLine("Resource widget Unavailable", Style.MUTED), context.columns)
        return
    if widget == "resource-strip":
        yield from render_resource_view(snapshot, context.columns, compact=True).styled_lines
    elif widget == "dispute-ledger":
        inc, exc = snapshot.scoped_disputes()
        if not inc:
            yield from _wrap(StyledLine("Disputes: none", Style.MUTED), context.columns)
        for dispute in inc:
            yield from render_dispute_inspector(
                dispute, context.columns, expanded=(tier_width(context) >= _WIDE_COLUMNS), selected_key=context.selected_key
            )
        if exc:
            yield from _wrap(StyledLine(f"Foreign-project disputes excluded: {len(exc)}", Style.MUTED), context.columns)


def render_resource_evidence(data: dict[str, Any], context: RenderContext) -> Iterator[StyledLine]:
    """Glyph ``specs.py`` evidence inspector hook for expanded resource & dispute inspection."""
    snapshot = _snapshot_from_data(data)
    if snapshot is None:
        yield from _wrap(StyledLine("Resource evidence Unavailable", Style.MUTED), context.columns)
        return
    yield from render_resource_view(
        snapshot, context.columns, expanded=True, selected_key=context.selected_key, tier_columns=tier_width(context)
    ).styled_lines


def build_seven_state_replay_fixtures(scope: ProjectScope | None = None) -> tuple[ResourceViewSnapshot, ...]:
    """Build deterministic 7-state replay sequence covering every SYN-6502 acceptance state."""
    active = scope or ProjectScope("ws-synth", "proj-gepa")
    foreign = ProjectScope(active.workspace_id, "proj-foreign")
    approval = ApprovalCapDecision(
        decision_id="dec-cap-001", plan_revision_sha256="b" * 64, scope=active,
        target="tinker/cispo-round-1", account="acct-primary", route="shoal.usesynth.ai/v1",
        resource_shape="32 contrast workers · lora r=16",
        material_side_effects=("provider_charge", "checkpoint_write"),
        max_exposure_usd_micros=25_000_000, expires_at_utc="2026-12-09T04:00:00Z",
        approval_meaning="Mints $25.00 scoped grant", refusal_meaning="Aborts with zero charge",
        disposition=ApprovalDisposition.PENDING,
    )
    advisor = AdvisorReviewRef(
        review_id="adv-rev-001", spec_ref="specs/resource-budget.md#v1", score_basis_points=8750,
        summary="Duplicate retry charge observed on worker timeout",
        context_sources=("spec", "tanha", "pressure", "memory"),
    )
    ticket = ExternalTicketRef(ExternalRefKind.LINEAR_ISSUE, "SYN-6502", "https://linear.app/synth/issue/SYN-6502", "synth")
    reply = ProviderReplyRecord("rep-001", "2026-12-09T02:20:00Z", "tinker", "Acknowledged retry charge", -3_500_000, "c" * 64, ticket)
    settlement = ProviderSettlementRecord("set-001", "2026-12-09T02:45:00Z", "tinker", "led-99104", 21_500_000, -3_500_000, "d" * 64)
    dsp_open = (
        ResourceDispute.open(
            dispute_id="dsp-001", event_id="evt-001", scope=active, run_id="run-gepa-42", job_id="job-gepa-42",
            workload=WorkloadKind.GEPA, target_kind=DisputeTargetKind.CHARGE_ATTRIBUTION,
            original_decision_id="dec-cap-001", affected_revision_sha256="a" * 64,
            reason="Duplicate retry charge after timeout", evidence_refs=("hc://run-gepa-42/receipts#seq=7",),
            actor_id="owner-1", occurred_at_utc="2026-12-09T02:10:00Z", disputed_usd_micros=3_500_000,
            external_ref=ticket, candidate_id="cand-07", evaluator_feedback_ref="eval-fb-07",
        )
        .begin_review(event_id="evt-002", actor_id="owner-1", occurred_at_utc="2026-12-09T02:15:00Z", note="Reviewing receipts", advisor_review=advisor)
        .record_provider_reply(event_id="evt-003", actor_id="owner-1", occurred_at_utc="2026-12-09T02:20:00Z", reply=reply)
    )
    dsp_settled = dsp_open.resolve(
        event_id="evt-004",
        resolution=DisputeResolution(
            "res-001", "2026-12-09T02:45:00Z", "owner-1", DisputeState.RESOLVED_ADJUSTED,
            "Adjusted per settled ledger", "dec-cap-001", "dec-cap-002", "adv-rev-001", -3_500_000, "e" * 64,
        ),
        occurred_at_utc="2026-12-09T02:45:00Z", provider_settlement=settlement,
    )
    m_active = ScopedMeter("mtr-active-usd", "run_spend", active, "usd_micros", "receipt", usd_micros=12_000_000, cap_usd_micros=25_000_000, receipt_id="rcpt-001")
    m_foreign = ScopedMeter("mtr-foreign-usd-leak", "run_spend", foreign, "usd_micros", "receipt", usd_micros=99_000_000, cap_usd_micros=100_000_000, receipt_id="rcpt-foreign-999")
    m_missing = ScopedMeter("mtr-active-pending", "pending_spend", active, "usd_micros", "unavailable", usd_micros=None, cap_usd_micros=25_000_000, unavailable_reason="provider_meter_unreported")
    base = ResourceViewSnapshot(
        schema=RESOURCE_SNAPSHOT_SCHEMA, scope=active, run_id="run-gepa-42", job_id="job-gepa-42",
        workload=WorkloadKind.GEPA, provider_capability="tinker.managed_training+sampling",
        replay_state=ResourceReplayState.QUEUED, seq=1, decisive_limit="lane_concurrency 4/4",
        available_action="Wait or cancel", selected_trial_id="trial-07", selected_decision_id="dec-cap-001",
        approval_custody_id="cust-001", queued_seconds=125, capacity_holder="run-gepa-41",
        cap_usd_micros=25_000_000, spend_unavailable_reason="not_started", receipt_id="rcpt-001",
        receipt_source="shoal.receipt", meters=(m_missing, m_foreign),
        candidate_id="cand-07", evaluator_feedback_ref="eval-fb-07",
    )
    return (
        base,
        replace(base, replay_state=ResourceReplayState.APPROVAL_REQUIRED, seq=2, decisive_limit="cap $25.00 approval", available_action="Approve / Deny / Reconsider", queued_seconds=None, capacity_holder=None, confirmed_usd_micros=0, outstanding_usd_micros=0, spend_unavailable_reason=None, approval_decision=approval),
        replace(base, replay_state=ResourceReplayState.STALE, seq=3, decisive_limit="grant expired", available_action="Refresh plan", queued_seconds=None, capacity_holder=None, stop_cause="approval_window_expired", spend_unavailable_reason="stale_receipt", approval_decision=replace(approval, disposition=ApprovalDisposition.STALE)),
        replace(base, replay_state=ResourceReplayState.DENIED, seq=4, decisive_limit="owner_denied", available_action="Reconsider plan", queued_seconds=None, capacity_holder=None, stop_cause="approval_denied", confirmed_usd_micros=0, outstanding_usd_micros=0, spend_unavailable_reason=None, approval_decision=replace(approval, disposition=ApprovalDisposition.DENIED), meters=(m_foreign,)),
        replace(base, replay_state=ResourceReplayState.OVER_BUDGET, seq=5, decisive_limit="usd_cap $25.00 reached", available_action="Bind new cap or stop", queued_seconds=None, capacity_holder=None, stop_cause="max_exposure_exceeded", reset_at_utc="2026-12-10T00:00:00Z", active_allocation="0 workers (halted)", confirmed_usd_micros=25_000_000, outstanding_usd_micros=3_500_000, spend_unavailable_reason=None, meters=(m_active, m_foreign)),
        replace(base, replay_state=ResourceReplayState.INVESTIGATING_DISPUTE, seq=6, decisive_limit="dispute dsp-001 open", available_action="Record resolution", queued_seconds=None, capacity_holder=None, stop_cause="charge_dispute_hold", confirmed_usd_micros=25_000_000, outstanding_usd_micros=3_500_000, spend_unavailable_reason=None, meters=(m_active, m_foreign), disputes=(dsp_open,)),
        replace(base, replay_state=ResourceReplayState.SETTLED, seq=7, decisive_limit="ledger settled $21.50", available_action="Inspect receipt", queued_seconds=None, capacity_holder=None, confirmed_usd_micros=21_500_000, outstanding_usd_micros=0, spend_unavailable_reason=None, receipt_id="rcpt-settled-001", receipt_source="provider.ledger", meters=(m_active, m_foreign), disputes=(dsp_settled,)),
    )


def replay_seven_states(
    fixtures: Sequence[ResourceViewSnapshot] | None = None, *, widths: Sequence[int] = DEFAULT_WIDTHS
) -> tuple[tuple[ParityReport, ...], list[str]]:
    """Replay all 7 states plus injected duplicate and delayed frames, verifying parity."""
    frames = tuple(build_seven_state_replay_fixtures() if fixtures is None else fixtures)
    if not frames:
        raise ResourceDisputeError(DisputeErrorCode.INVALID_FIELD, "replay fixtures cannot be empty")
    current = frames[0]
    dispositions = ["applied"]
    reports = [verify_headless_glyph_parity(current, widths)]
    for idx in range(1, len(frames)):
        current, disp = apply_replay_update(current, frames[idx])
        dispositions.append(disp)
        reports.append(verify_headless_glyph_parity(current, widths))
        dup_state, dup_disp = apply_replay_update(current, frames[idx])
        del_state, del_disp = apply_replay_update(dup_state, frames[idx - 1])
        dispositions.extend((dup_disp, del_disp))
        for attr in ("selected_trial_id", "selected_decision_id", "approval_custody_id", "receipt_id"):
            if getattr(del_state, attr) != getattr(current, attr):
                raise ResourceDisputeError(DisputeErrorCode.INVALID_FIELD, f"{attr} drifted on delayed frame")
        current = del_state
    return tuple(reports), dispositions
