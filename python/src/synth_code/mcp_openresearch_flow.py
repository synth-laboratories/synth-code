"""Tier 4 OpenResearch (`synth.flow.v1`) workspace exporter and host validator (ADR-002)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from .limits import LIMITS
from .mcp_flow_lanes import REMOTE_LANES
from .mcp_host.modern_client import MCP_PROTOCOL_VERSION_20260728
from .mcp_host.refusal import Code, McpRefusal, Stage
from .mcp_openresearch_items import (
    DEFAULT_TIMESTAMP_UTC,
    build_accounting_block,
    build_block_flow_item,
    build_object_flow_item,
    build_proof_flow_item,
    build_visibility_policy_wire,
    deterministic_ulid,
    normalize_v1_utc,
)
from .mcp_workspace_models import (
    VISIBILITY_RANK,
    EpistemicVerdict,
    NotebookBlockProjection,
    ProofReceiptProjection,
    ResearchObjectEnvelope,
    ResearchObjectKind,
    SynthEntityRef,
    VisibilityPolicy,
    VisibilityScope,
    WorkspaceMcpError,
    WorkspaceProfile,
    canonical_sha256_hex,
    loads_strict_json,
)

if TYPE_CHECKING:
    from .mcp_serve_workspace import WorkspaceMcpStore

__all__ = ("CORE_ITEM_TYPES", "FLOW_EVENTS_SCHEMA_VERSION", "FLOW_SCHEMA_VERSION", "ONTOLOGY_ROOT_DIGEST_SHA256", "OPENRESEARCH_FLOW_ROOT_SHA256", "ParsedFlowEnvelope", "export_workspace_flow_envelope", "parse_openresearch_flow_envelope", "validate_openresearch_flow_event")

FLOW_SCHEMA_VERSION: Final = "synth.flow.v1"
FLOW_EVENTS_SCHEMA_VERSION: Final = "synth.flow.event.v1"
OPENRESEARCH_FLOW_ROOT_SHA256: Final = "1a528dddfba782bd4614f8e164acfd4e4a678a877d13bf354eb9866bf72f933b"
ONTOLOGY_ROOT_DIGEST_SHA256: Final = "2c4a1645783d6199b3362f40250f83348601c1e01250227532eb7f5c6b24dbb2"
DEFAULT_TRANCHE_CAP_USD_MICROS: Final = LIMITS.flow_tranche_cap_usd_micros
_CROCKFORD: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_EXT_KEY_RE: Final = re.compile(r"^x_[a-z0-9_]+:[a-z0-9_.:-]+$")
_EXT_ITEM_RE: Final = re.compile(r"^(?:x_(?:paradigm|hillclimb|chq|opentheory|swarms):[a-z][a-z0-9_.-]{1,63}|x_plugin:[a-z0-9][a-z0-9._-]{1,47}:[a-z][a-z0-9_.-]{1,63})$")
CORE_ITEM_TYPES: Final = frozenset({"question", "source_passage", "idea", "experiment", "run_binding", "result", "comparison", "proof_receipt", "decision_request", "decision_verdict", "notebook_block", "contribution", "feedback_report"})
_KIND_TO_TYPE: Final[dict[ResearchObjectKind, str]] = {
    ResearchObjectKind.QUESTION: "question", ResearchObjectKind.SOURCE: "source_passage", ResearchObjectKind.IDEA: "idea", ResearchObjectKind.EXPERIMENT: "experiment", ResearchObjectKind.JOB: "run_binding",
    ResearchObjectKind.RESULT: "result", ResearchObjectKind.PROOF: "proof_receipt", ResearchObjectKind.DECISION: "decision_verdict", ResearchObjectKind.RESEARCH_NOTE: "notebook_block", ResearchObjectKind.CONTRIBUTION: "contribution",
}
_VIS_MAP: Final[dict[str, VisibilityScope]] = {"private_local": VisibilityScope.PRIVATE_LOCAL, "private": VisibilityScope.PRIVATE_LOCAL, "workspace": VisibilityScope.WORKSPACE, "team_shared": VisibilityScope.TEAM_SHARED, "public_chq": VisibilityScope.PUBLIC_CHQ, "public": VisibilityScope.PUBLIC_CHQ}
_FLOW_STATUSES: Final = frozenset({"created", "in_progress", "awaiting_input", "completed", "incomplete", "input_required", "in_doubt", "failed"})
_ITEM_STATUSES: Final = frozenset({"in_progress", "completed", "incomplete", "input_required", "in_doubt", "failed", "blocked"})
_SERVICES: Final = frozenset({"paradigm", "hillclimb", "synth_code", "synth-code", "synth_cloud", "cloud_core", "swarms", "chq", "opentheory", "synth_decide", "decide", "index", "external_plugin"})
_EDGE_RELS: Final = frozenset({"supports", "refutes", "neutral", "inconclusive", "tests_assumption", "derived_from", "reproduces", "proves", "supersedes", "approved_by", "cites", "proposes", "tests", "executes", "produces", "compares", "requests_decision", "decides", "documents", "contributes", "reports_feedback"})
_PASSIVE_EVENTS: Final = frozenset({"flow.created", "item.added", "item.delta", "item.completed", "edge.added", "measurement.updated", "decision.recorded", "flow.completed", "flow.incomplete"})
_ALL_EVENTS: Final = _PASSIVE_EVENTS | frozenset({"mrtr.input_required"})
_ENVELOPE_KEYS: Final = frozenset({"schema_version", "flow_id", "parent_flow_id", "status", "epistemic_state", "incomplete_details", "in_doubt_reconciliation", "producer", "visibility", "items", "edges", "accounting", "continuation", "cache_policy", "ui_views", "events", "events_schema", "wake", "extensions", "created_at_utc", "updated_at_utc", "envelope_digest_sha256"})
_ITEM_COMMON: Final = frozenset({"id", "item_id", "type", "revision", "digest_sha256", "content_digest_sha256", "status", "epistemic_state", "visibility", "summary", "payload", "extensions", "entity_ref", "provenance", "in_doubt_reconciliation", "wake"})
_ITEM_EXTRA: Final[dict[str, frozenset[str]]] = {
    "question": frozenset({"title", "statement", "assumptions", "inclusion_rule", "object_envelope"}),
    "source_passage": frozenset({"title", "authors", "citation_key", "span_anchor", "excerpt_text", "evidence_relation"}),
    "idea": frozenset({"title", "hypothesis", "parent_question_ref", "target_assumptions", "proposed_mechanism"}),
    "experiment": frozenset({"title", "protocol_digest_sha256", "idea_ref", "dataset_split_fence", "compute_lane", "estimated_cost"}),
    "run_binding": frozenset({"binding", "execution_status", "cleanup_status", "compute_lane", "retention_until_utc", "cost"}),
    "result": frozenset({"experiment_ref", "run_binding_ref", "metrics", "cost", "evidence_relation", "artifact_refs"}),
    "comparison": frozenset({"baseline_ref", "candidate_refs", "metric_deltas"}),
    "proof_receipt": frozenset({"theorem_name", "prover", "toolchain_version", "mathlib_rev", "source_digest_sha256", "receipt_digest_sha256", "remote_lane", "signature_alg", "signature_hex", "offline_verifiable", "proof_uri", "verification_cost"}),
    "decision_request": frozenset({"mrtr_request_id", "operation_digest_sha256", "requested_action", "required_authority", "tranche_impact", "visibility_transition", "supervision_inputs", "request_state_token", "expires_at_utc"}),
    "decision_verdict": frozenset({"decision_bridge", "mrtr_request_id", "human_signature_hex", "nonce_consumed"}),
    "notebook_block": frozenset({"block_kind", "content_markdown", "ui_resource_uri", "cited_refs", "span_anchors", "passive_only"}),
    "contribution": frozenset({"chq_uri", "target_visibility", "preview_only", "stripped_private_fields", "included_refs", "promotion_decision_ref", "commit_sha"}),
    "feedback_report": frozenset({"surface", "category", "repro_steps", "why_needed", "how_used", "severity", "triage_ticket_ref"}),
}
_EXT_ITEM_KEYS: Final = frozenset({"extension_namespace", "extension_schema_uri", "extension_schema_digest_sha256", "fallback_summary"})
_EDGE_KEYS: Final = frozenset({"id", "edge_id", "from", "from_item_id", "to", "to_item_id", "relation", "epistemic_state", "from_digest_sha256", "to_digest_sha256", "target_assumption_id", "span_anchor", "rationale", "created_at_utc", "extensions"})
_ACCOUNTING_KEYS: Final = frozenset({"usd_micros", "chq_credits", "compute_seconds", "tokens", "pricing_revision", "capability_evidence_sha256", "tranche_cap_usd_micros", "subscription_isolated"})
_TOKEN_SUBKEYS: Final = frozenset({"input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens"})
_EVENT_KEYS: Final = frozenset({"schema_version", "stream_id", "seq", "event_id", "flow_id", "emitted_at_utc", "wake", "visibility", "type", "event_type", "payload", "extensions", "producer", "cache_policy", "initial_accounting", "output_index", "item", "item_id", "delta_seq", "op", "field_path", "value", "delta_digest_sha256", "final_status", "epistemic_state", "edge", "metric", "cost", "accounting", "decision_request_item_id", "continuation", "decision_verdict_item_id", "mrtr_request_id", "decision_bridge", "resumes_flow", "incomplete_details", "in_doubt_reconciliation", "envelope_digest_sha256"})
_MEASURE_KEYS: Final = frozenset({"state", "unit", "amount", "value", "unavailable_reason", "reason", "name", "rational_exact"})
_REF_REL_MAP: Final = (("parent_question_ref", "derived_from"), ("idea_ref", "derived_from"), ("experiment_ref", "derived_from"), ("source_ref", "derived_from"), ("included_refs", "derived_from"), ("cited_refs", "derived_from"))
_CANONICAL_EDGE_RELS: Final = frozenset({"supports", "refutes", "neutral", "derived_from", "reproduces", "proves", "supersedes", "approved_by", "inconclusive", "tests_assumption"})


def _refuse(cause: str) -> McpRefusal:
    return McpRefusal(Code.TRANSPORT_FAILED, Stage.RESULT, cause)


def _load_obj(raw: Mapping[str, Any] | str | bytes, label: str) -> Mapping[str, Any]:
    if isinstance(raw, (str, bytes)):
        try:
            raw = loads_strict_json(raw, field=label)
        except WorkspaceMcpError as exc:
            raise _refuse(str(exc)) from exc
    if not isinstance(raw, Mapping):
        raise _refuse(f"{label} must be a JSON object")
    return raw


def _ulid(prefix: str, seed: Mapping[str, Any]) -> str:
    return deterministic_ulid(prefix, seed)


def _parse_vis(raw: object, label: str) -> VisibilityScope:
    if isinstance(raw, VisibilityScope):
        return raw
    val = raw.get("visibility") if isinstance(raw, Mapping) else raw
    if isinstance(val, str) and val in _VIS_MAP:
        return _VIS_MAP[val]
    raise _refuse(f"{label}: invalid visibility scope {val!r}")


def _check_ext(raw: object, label: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, Mapping):
        raise _refuse(f"{label}.extensions must be an object")
    for k in sorted(raw):
        if not isinstance(k, str) or not _EXT_KEY_RE.fullmatch(k):
            raise _refuse(f"{label}.extensions has invalid namespaced key {k!r}")


def _check_measure(
    raw: object,
    label: str,
    *,
    unit: str | None = None,
    int_only: bool = False,
    allow_negative: bool = False,
) -> None:
    if not isinstance(raw, Mapping):
        raise _refuse(f"{label} must be an object")
    bad = sorted(set(raw) - _MEASURE_KEYS)
    if bad:
        raise _refuse(f"unknown_core_field: {label} has unknown fields: {', '.join(bad)}")
    state = raw.get("state")
    if state not in ("measured", "unavailable"):
        raise _refuse(f"{label}.state must be 'measured' or 'unavailable'")
    if unit is not None and raw.get("unit") is not None and raw.get("unit") != unit:
        raise _refuse(f"accounting_unit_mismatch: {label}.unit={raw.get('unit')!r} != {unit!r}")
    val = raw["amount"] if "amount" in raw else raw.get("value")
    reason = raw["unavailable_reason"] if "unavailable_reason" in raw else raw.get("reason")
    if state == "unavailable":
        if raw.get("amount") is not None or raw.get("value") is not None:
            raise _refuse(f"unavailable_coerced_to_zero: {label} unavailable measurement must have null value/amount")
        if not isinstance(reason, str) or not reason.strip():
            raise _refuse(f"{label} unavailable measurement requires non-empty unavailable_reason/reason")
        return
    if isinstance(val, bool) or val is None or (int_only and (type(val) is not int or (not allow_negative and val < 0))) or (not int_only and (not isinstance(val, (int, float)) or not math.isfinite(val) or (not allow_negative and val < 0))):
        raise _refuse(f"{label} measured quantity must be a valid non-negative number")
    if reason is not None:
        raise _refuse(f"{label} measured quantity must not carry unavailable_reason/reason")


def _check_accounting(raw: object, *, require_all: bool = True) -> None:
    if not isinstance(raw, Mapping):
        raise _refuse("accounting must be an object")
    bad = sorted(set(raw) - _ACCOUNTING_KEYS)
    if bad:
        raise _refuse(f"unknown_core_field: accounting has unknown fields: {', '.join(bad)}")
    if require_all and not {"usd_micros", "chq_credits", "compute_seconds", "tokens"}.issubset(raw):
        raise _refuse("accounting missing required ledgers: usd_micros, chq_credits, compute_seconds, tokens")
    for k, int_only in (("usd_micros", True), ("chq_credits", True), ("compute_seconds", False)):
        if k in raw:
            _check_measure(raw[k], f"accounting.{k}", unit=k, int_only=int_only)
    if "tokens" in raw:
        toks = raw["tokens"]
        if not isinstance(toks, Mapping):
            raise _refuse("accounting.tokens must be an object")
        if "state" in toks:
            _check_measure(toks, "accounting.tokens", unit="tokens", int_only=True)
        else:
            if set(toks) != _TOKEN_SUBKEYS:
                raise _refuse("accounting.tokens ledger must define input/output/cached_input/reasoning tokens")
            for sub in sorted(_TOKEN_SUBKEYS):
                _check_measure(toks[sub], f"accounting.tokens.{sub}", int_only=True)
    if "subscription_isolated" in raw and raw["subscription_isolated"] is not True:
        raise _refuse("accounting.subscription_isolated must be true")


def validate_openresearch_flow_event(event: Mapping[str, Any] | str | bytes) -> dict[str, Any]:
    """Validate one `synth.flow.event.v1` / `synth.flow.v1` streaming event fail-closed."""
    obj = _load_obj(event, "flow_event")
    bad = sorted(set(obj) - _EVENT_KEYS)
    if bad:
        raise _refuse(f"unknown_core_field: flow event has unknown fields: {', '.join(bad)}")
    if obj.get("schema_version") not in (FLOW_EVENTS_SCHEMA_VERSION, FLOW_SCHEMA_VERSION):
        raise _refuse(f"invalid event schema_version {obj.get('schema_version')!r}")
    if "event_type" in obj and "type" in obj and obj["event_type"] != obj["type"]:
        raise _refuse("conflicting_event_type: flow event names disagree")
    ev_type = obj.get("event_type", obj.get("type"))
    if not isinstance(ev_type, str) or ev_type not in _ALL_EVENTS:
        raise _refuse(f"unknown flow event type {ev_type!r}")
    if type(obj.get("seq")) is not int or obj["seq"] < 1:
        raise _refuse("flow event seq must be a positive integer")
    wake = obj.get("wake", False)
    if type(wake) is not bool:
        raise _refuse("flow event wake must be a boolean")
    if wake is True and ev_type in _PASSIVE_EVENTS:
        raise _refuse(f"passive_wake_forbidden: passive event {ev_type!r} cannot set wake=true")
    _check_ext(obj.get("extensions"), "flow_event")
    if isinstance(obj.get("payload"), Mapping) and "accounting" in obj["payload"]:
        _check_accounting(obj["payload"]["accounting"], require_all=False)
    if "accounting" in obj:
        _check_accounting(obj["accounting"], require_all=False)
    return dict(obj)


@dataclass(frozen=True, slots=True)
class ParsedFlowEnvelope:
    """Validated `synth.flow.v1` FlowEnvelope parsed by the host."""

    schema_version: str
    flow_id: str
    status: str
    visibility: VisibilityScope | None
    items: tuple[dict[str, Any], ...]
    edges: tuple[dict[str, Any], ...]
    accounting: dict[str, Any]
    envelope_digest_sha256: str | None
    raw: dict[str, Any]

    def to_wire(self) -> dict[str, Any]:
        return dict(self.raw)


def _check_item(raw: object, idx: int, min_vis: VisibilityScope | None) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        raise _refuse(f"items[{idx}] must be an object")
    itype = raw.get("type")
    if not isinstance(itype, str):
        raise _refuse(f"items[{idx}].type must be a string")
    if itype in CORE_ITEM_TYPES:
        allowed = _ITEM_COMMON | _ITEM_EXTRA[itype]
    elif _EXT_ITEM_RE.fullmatch(itype):
        allowed = _ITEM_COMMON | _EXT_ITEM_KEYS
    else:
        raise _refuse(f"items[{idx}] has invalid item type {itype!r}")
    bad = sorted(set(raw) - allowed)
    if bad:
        raise _refuse(f"unknown_core_field: items[{idx}] has unknown fields: {', '.join(bad)}")
    if "id" in raw and "item_id" in raw and raw["id"] != raw["item_id"]:
        raise _refuse(f"items[{idx}] has conflicting item IDs")
    iid = raw.get("id", raw.get("item_id"))
    if not isinstance(iid, str) or not iid.strip():
        raise _refuse(f"items[{idx}] missing non-empty id/item_id")
    if raw.get("status") is not None and (not isinstance(raw["status"], str) or raw["status"] not in _ITEM_STATUSES):
        raise _refuse(f"items[{idx}] has invalid status {raw.get('status')!r}")
    if ("wake" in raw and raw["wake"] is not False) or (itype == "notebook_block" and "passive_only" in raw and raw["passive_only"] is not True):
        raise _refuse(f"passive_wake_forbidden: items[{idx}] violates passive anti-wake invariant")
    if raw.get("evidence_relation") == "contrary":
        raise _refuse("coercion_forbidden: legacy 'contrary' evidence_relation is forbidden")
    if "evidence_relation" in raw and raw["evidence_relation"] not in (*EpistemicVerdict, "neutral"):
        raise _refuse(f"invalid_evidence_relation: items[{idx}] has unknown evidence relation")
    if itype == "proof_receipt" and "remote_lane" in raw and (
        not isinstance(raw["remote_lane"], str) or raw["remote_lane"] not in REMOTE_LANES
    ):
        raise _refuse(f"forbidden_remote_lane: items[{idx}] has unknown proof lane")
    _check_ext(raw.get("extensions"), f"items[{idx}]")
    if "visibility" in raw:
        ivis = _parse_vis(raw["visibility"], f"items[{idx}].visibility")
        if min_vis is not None and VISIBILITY_RANK[ivis] < VISIBILITY_RANK[min_vis]:
            raise _refuse(f"private_projection_leak: item {iid!r} ({ivis.value}) leaked into {min_vis.value} envelope")
    elif min_vis is not None:
        raise _refuse(f"private_projection_leak: items[{idx}] lacks a visibility scope")
    for ckey in ("cost", "estimated_cost", "verification_cost", "tranche_impact"):
        if ckey in raw:
            _check_measure(raw[ckey], f"items[{idx}].{ckey}", int_only=True)
    for mi, m in enumerate(raw.get("metrics") if isinstance(raw.get("metrics"), list) else ()):
        _check_measure(m, f"items[{idx}].metrics[{mi}]", allow_negative=True)
    if isinstance(raw.get("payload"), Mapping):
        for mk in ("cost", "usd_micros", "chq_credits", "compute_seconds", "tokens"):
            if isinstance(raw["payload"].get(mk), Mapping) and "state" in raw["payload"][mk]:
                _check_measure(raw["payload"][mk], f"items[{idx}].payload.{mk}")
    return iid, dict(raw)


def parse_openresearch_flow_envelope(
    payload: Mapping[str, Any] | str | bytes,
    *,
    expected_visibility: VisibilityScope | str | None = None,
) -> ParsedFlowEnvelope:
    """Validate an incoming `synth.flow.v1` FlowEnvelope from any Synth service fail-closed."""
    obj = _load_obj(payload, "flow_envelope")
    bad = sorted(set(obj) - _ENVELOPE_KEYS)
    if bad:
        raise _refuse(f"unknown_core_field: FlowEnvelope has unknown fields: {', '.join(bad)}")
    if obj.get("schema_version") != FLOW_SCHEMA_VERSION:
        raise _refuse(f"expected schema_version {FLOW_SCHEMA_VERSION!r}, got {obj.get('schema_version')!r}")
    flow_id = obj.get("flow_id")
    if not isinstance(flow_id, str) or not flow_id.strip() or any(c.isspace() for c in flow_id):
        raise _refuse("FlowEnvelope.flow_id must be a non-empty string without whitespace")
    status = obj.get("status")
    if not isinstance(status, str) or status not in _FLOW_STATUSES:
        raise _refuse(f"FlowEnvelope has invalid status {status!r}")
    if "wake" in obj and obj["wake"] is not False:
        raise _refuse("passive_wake_forbidden: FlowEnvelope.wake must be false")
    if status == "in_doubt":
        rec = obj.get("in_doubt_reconciliation")
        if not isinstance(rec, Mapping) or not rec.get("reconciliation_owner") or not rec.get("recovery_action"):
            raise _refuse("in_doubt FlowEnvelope requires in_doubt_reconciliation with owner and recovery_action")
    prod = obj.get("producer")
    if prod is not None and (not isinstance(prod, Mapping) or prod.get("service") not in _SERVICES or prod.get("mcp_protocol_version", MCP_PROTOCOL_VERSION_20260728) != MCP_PROTOCOL_VERSION_20260728):
        raise _refuse(f"FlowEnvelope.producer invalid: {prod!r}")
    _check_ext(obj.get("extensions"), "FlowEnvelope")
    env_vis = _parse_vis(obj["visibility"], "FlowEnvelope.visibility") if "visibility" in obj else None
    if expected_visibility is not None:
        required = _parse_vis(expected_visibility, "expected_visibility")
        if env_vis is None or VISIBILITY_RANK[env_vis] < VISIBILITY_RANK[required]:
            raise _refuse("private_projection_leak: envelope lacks the required visibility")
    # A weaker caller minimum cannot relax the envelope's own visibility.
    min_vis = env_vis
    raw_items, raw_edges = obj.get("items"), obj.get("edges")
    if not isinstance(raw_items, list) or not isinstance(raw_edges, list):
        raise _refuse("FlowEnvelope.items and FlowEnvelope.edges must be lists")
    items_out, seen_ids = [], set()
    for idx, ri in enumerate(raw_items):
        iid, item_dict = _check_item(ri, idx, min_vis)
        if iid in seen_ids:
            raise _refuse(f"duplicate_item_id: duplicate item id {iid!r}")
        seen_ids.add(iid)
        items_out.append(item_dict)
    edges_out = []
    for idx, edge in enumerate(raw_edges):
        if not isinstance(edge, Mapping):
            raise _refuse(f"edges[{idx}] must be an object")
        bad_ek = sorted(set(edge) - _EDGE_KEYS)
        if bad_ek:
            raise _refuse(f"unknown_core_field: edges[{idx}] has unknown fields: {', '.join(bad_ek)}")
        src, dst, rel = edge.get("from") or edge.get("from_item_id"), edge.get("to") or edge.get("to_item_id"), edge.get("relation")
        if not isinstance(src, str) or not src.strip() or not isinstance(dst, str) or not dst.strip() or not isinstance(rel, str) or rel not in _EDGE_RELS:
            raise _refuse(f"edges[{idx}] invalid endpoints or relation {rel!r}")
        _check_ext(edge.get("extensions"), f"edges[{idx}]")
        edges_out.append(dict(edge))
    _check_accounting(obj.get("accounting"), require_all=True)
    if "events" in obj:
        if not isinstance(obj["events"], list):
            raise _refuse("FlowEnvelope.events must be a list")
        last_seq = 0
        for ev in obj["events"]:
            seq = validate_openresearch_flow_event(ev)["seq"]
            if seq <= last_seq:
                raise _refuse("non_monotonic_seq: FlowEnvelope.events must have strictly increasing seq")
            last_seq = seq
    digest = obj.get("envelope_digest_sha256")
    if digest is not None and (
        not isinstance(digest, str)
        or not _SHA256_RE.fullmatch(digest)
        or digest != canonical_sha256_hex({k: v for k, v in obj.items() if k != "envelope_digest_sha256"})
    ):
        raise _refuse("envelope_digest_mismatch: envelope_digest_sha256 invalid or tampered")
    return ParsedFlowEnvelope(FLOW_SCHEMA_VERSION, flow_id, status, env_vis, tuple(items_out), tuple(edges_out), dict(obj["accounting"]), digest, dict(obj))


def _ref_ids(value: object) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, Mapping):
        rid = value.get("entity_id") or value.get("object_id")
        return [rid.strip()] if isinstance(rid, str) and rid.strip() else []
    return [r for entry in value for r in _ref_ids(entry)] if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else []


def _recorded_target(
    ref: SynthEntityRef,
    visible: Mapping[str, ResearchObjectEnvelope],
) -> ResearchObjectEnvelope | None:
    """A historical decision or proof cannot attach to the latest revision by ID alone."""
    target = visible.get(ref.entity_id)
    if target is None:
        return None
    ResearchObjectEnvelope.from_dict(target.to_wire())
    if (ref.kind, ref.revision, ref.content_digest_sha256) != (
        target.kind.value,
        target.revision,
        target.content_digest_sha256,
    ):
        raise WorkspaceMcpError("invalid_flow_target", "target revision or digest mismatch")
    return target


def _approval_edges(
    item: Mapping[str, Any],
    visible: Mapping[str, ResearchObjectEnvelope],
) -> list[tuple[str, str, str]]:
    bridge = item["decision_bridge"]
    if (
        bridge["state"] != "ratified"
        or bridge["verdict"] not in ("publish", "promote")
        or bridge["decided_by_kind"] != "human"
        or item["nonce_consumed"] is not True
        or item["epistemic_state"] != "terminal"
    ):
        return []
    edges = []
    for raw in bridge["target_refs"]:
        target = _recorded_target(SynthEntityRef.parse(raw), visible)
        if target is not None and target.kind in (ResearchObjectKind.EXPERIMENT, ResearchObjectKind.CONTRIBUTION):
            edges.append((target.object_id, bridge["decision_id"], "approved_by"))
    return edges


def _proof_edges(
    proof_id: str,
    claim: SynthEntityRef,
    visible: Mapping[str, ResearchObjectEnvelope],
) -> list[tuple[str, str, str]]:
    if not isinstance(claim, SynthEntityRef) or claim.kind not in ("question", "idea"):
        raise WorkspaceMcpError("invalid_flow_target", "proof requires a question or idea")
    if _recorded_target(claim, visible) is None:
        return []
    return [(proof_id, claim.entity_id, "proves")]


def export_workspace_flow_envelope(store: WorkspaceMcpStore, *, visibility: VisibilityScope | str = VisibilityScope.WORKSPACE, flow_id: str | None = None, profile: WorkspaceProfile | None = None) -> dict[str, Any]:
    """Export a deterministic, visibility-projected ADR-002 Draft 2020-12 `synth.flow.v1` FlowEnvelope."""
    try:
        target = _parse_vis(visibility, "visibility")
    except McpRefusal as exc:
        raise WorkspaceMcpError("invalid_visibility", exc.cause) from exc
    if flow_id is not None and (not isinstance(flow_id, str) or not flow_id.strip() or any(c.isspace() for c in flow_id)):
        raise WorkspaceMcpError("invalid_flow_id", "flow_id must be a non-empty string without whitespace")
    from .mcp_serve_workspace import _default_workspace_tools, build_local_server_card

    def _visible(policy: Any) -> bool:
        return VISIBILITY_RANK[policy.visibility] >= VISIBILITY_RANK[target] and (profile is None or profile.permits(policy))

    # Copy each revision once so filtering and serialization use the same snapshot.
    with store._lock:
        visible_objs = {
            oid: history[-1]
            for oid, history in sorted(store._objects.items())
            if _visible(history[-1].visibility)
        }
        blocks = dict(store._blocks)
        proofs = dict(store._proofs)
    timestamps = [
        normalize_v1_utc(o.provenance.get("created_at_utc"), "")
        for o in visible_objs.values()
        if normalize_v1_utc(o.provenance.get("created_at_utc"), "")
    ]
    created_at = min(timestamps) if timestamps else DEFAULT_TIMESTAMP_UTC
    updated_at = max(timestamps) if timestamps else created_at

    items: list[dict[str, Any]] = []
    item_ids: dict[str, str] = {}
    digests: dict[str, str] = {}
    item_ep: dict[str, str] = {}
    item_ts: dict[str, str] = {}
    raw_edges: list[tuple[str, str, str]] = []
    m_int: dict[str, int] = {}
    m_tok: dict[str, int] = {}
    m_comp: list[float] = []

    for oid, obj in visible_objs.items():
        iid = deterministic_ulid("itm", {"source_id": oid})
        item = build_object_flow_item(
            obj,
            item_id=iid,
            item_type=_KIND_TO_TYPE[obj.kind],
            workspace_id=store.workspace_id,
            plugin_id=store.server_name,
            fallback_ts=updated_at,
            obj_index=visible_objs,
        )
        items.append(item)
        item_ids[oid] = iid
        digests[oid] = item["content_digest_sha256"]
        item_ep[oid] = item["epistemic_state"]
        item_ts[oid] = item["provenance"]["created_at_utc"]
        if obj.kind is ResearchObjectKind.DECISION:
            raw_edges.extend(_approval_edges(item, visible_objs))
        if (
            obj.kind is ResearchObjectKind.PROOF and "claim_ref" in obj.payload
            and obj.certainty.value == "terminal" and obj.verdict == "supports"
        ):
            raw_edges.extend(_proof_edges(oid, SynthEntityRef.parse(obj.payload["claim_ref"]), visible_objs))
        for rk, rel in _REF_REL_MAP:
            raw_edges.extend((oid, tid, rel) for tid in _ref_ids(obj.payload.get(rk)))
        for b in obj.payload.get("evidence_bindings") or ():
            if (
                isinstance(b, Mapping) and isinstance(b.get("relation"), str)
                and b["relation"] in _CANONICAL_EDGE_RELS and b["relation"] not in ("approved_by", "proves")
            ):
                raw_edges.extend((oid, tid, str(b["relation"])) for tid in _ref_ids(b.get("source_ref") or b.get("entity_ref")))
        for sm in (obj.telemetry, obj.payload):
            for k in ("usd_micros", "chq_credits"):
                e = sm.get(k)
                if isinstance(e, Mapping) and e.get("state") == "measured" and type(e.get("amount")) is int and e["amount"] >= 0:
                    m_int[k] = m_int.get(k, 0) + e["amount"]
            tok = sm.get("tokens")
            if isinstance(tok, Mapping):
                for sub in _TOKEN_SUBKEYS:
                    se = tok.get(sub)
                    if isinstance(se, Mapping) and se.get("state") == "measured" and type(se.get("amount")) is int and se["amount"] >= 0:
                        m_tok[sub] = m_tok.get(sub, 0) + se["amount"]
            c = sm.get("compute_seconds")
            if isinstance(c, Mapping) and c.get("state") == "measured" and isinstance(c.get("value"), (int, float)) and not isinstance(c.get("value"), bool) and math.isfinite(c["value"]) and c["value"] >= 0:
                m_comp.append(float(c["value"]))

    for bid in sorted(blocks):
        blk: NotebookBlockProjection = blocks[bid]
        if _visible(blk.visibility) and blk.block_id not in digests:
            iid = deterministic_ulid("itm", {"source_id": blk.block_id})
            item = build_block_flow_item(blk, item_id=iid, workspace_id=store.workspace_id, plugin_id=store.server_name, fallback_ts=updated_at)
            items.append(item)
            item_ids[blk.block_id] = iid
            digests[blk.block_id] = item["content_digest_sha256"]
            item_ep[blk.block_id] = item["epistemic_state"]
            item_ts[blk.block_id] = item["provenance"]["created_at_utc"]

    for pid in sorted(proofs):
        rcpt: ProofReceiptProjection = proofs[pid]
        if _visible(rcpt.visibility):
            peid = rcpt.proof_ref.entity_id
            if peid not in digests:
                iid = deterministic_ulid("itm", {"source_id": peid})
                item = build_proof_flow_item(rcpt, item_id=iid, workspace_id=store.workspace_id, plugin_id=store.server_name, fallback_ts=updated_at)
                items.append(item)
                item_ids[peid] = iid
                digests[peid] = item["content_digest_sha256"]
                item_ep[peid] = item["epistemic_state"]
                item_ts[peid] = item["provenance"]["created_at_utc"]
                if (
                    rcpt.evidence is not None and rcpt.evidence.claim_ref is not None
                    and rcpt.certainty.value == "terminal" and rcpt.verdict.value == "supports"
                ):
                    raw_edges.extend(_proof_edges(peid, rcpt.evidence.claim_ref, visible_objs))
            else:
                raise WorkspaceMcpError("duplicate_proof_receipt", "conflicting proof projections")

    edges, seen_edges = [], set()
    for src, dst, rel in sorted(raw_edges):
        if src != dst and src in digests and dst in digests and rel in _CANONICAL_EDGE_RELS and (src, dst, rel) not in seen_edges:
            seen_edges.add((src, dst, rel))
            src_iid, dst_iid = item_ids[src], item_ids[dst]
            edges.append({
                "edge_id": deterministic_ulid("edg", {"from_item_id": src_iid, "to_item_id": dst_iid, "relation": rel}),
                "from_item_id": src_iid,
                "to_item_id": dst_iid,
                "relation": rel,
                "epistemic_state": item_ep[src],
                "from_digest_sha256": digests[src],
                "to_digest_sha256": digests[dst],
                "created_at_utc": max(item_ts[src], item_ts[dst]),
            })

    env_policy = build_visibility_policy_wire(
        VisibilityPolicy(
            visibility=target,
            owner_profile_id=profile.profile_id if profile is not None else "workspace-local",
            workspace_id=store.workspace_id,
            required_capabilities=("workspace_read",),
        )
    )
    envelope: dict[str, Any] = {
        "schema_version": FLOW_SCHEMA_VERSION,
        "flow_id": flow_id or deterministic_ulid("flw", {"workspace_id": store.workspace_id, "visibility": target.value}),
        "status": "completed",
        "incomplete_details": None,
        "producer": {
            "service": "synth_code",
            "mcp_protocol_version": MCP_PROTOCOL_VERSION_20260728,
            "server_card_digest_sha256": canonical_sha256_hex(build_local_server_card(store, tools=_default_workspace_tools())),
            "surface_operation": "workspace_flow_export",
        },
        "visibility": env_policy,
        "items": items,
        "edges": edges,
        "accounting": build_accounting_block(
            usd_micros=m_int.get("usd_micros"),
            chq_credits=m_int.get("chq_credits"),
            compute_seconds=sum(m_comp) if m_comp else None,
            token_totals=m_tok,
            tranche_cap_usd_micros=DEFAULT_TRANCHE_CAP_USD_MICROS,
        ),
        "continuation": None,
        "cache_policy": {
            "scope": "public" if target is VisibilityScope.PUBLIC_CHQ else "no_store",
            "max_age_seconds": 60 if target is VisibilityScope.PUBLIC_CHQ else 0,
            "deterministic_ordering": True,
        },
        "created_at_utc": created_at,
        "updated_at_utc": updated_at,
    }
    envelope["envelope_digest_sha256"] = canonical_sha256_hex(envelope)
    return envelope
