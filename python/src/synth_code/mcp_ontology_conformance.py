"""Canonical cross-language Synth Ontology v1 decoders & conformance models for `synth-code`.

Implements bit-for-bit parity with `synth.ontology.golden_vectors.v1`:
- `CostMeasurement` (`state`, `unit`, `amount`, `unavailable_reason`) enforcing `missing_measurement_is_never_zero`.
- `MetricMeasurement` (`name`, `unit`, `state`, `value`, `unavailable_reason`) enforcing `missing_measurement_is_never_zero`.
- `JobRunBinding` (`synth.job.run_binding.v1`: `job_<ulid>` <-> `run_<22-b64url>`).
- `DecisionBridge` (`synth.decision.bridge.v1`: `dec_<ulid>`, `EvidenceBinding`, `SupervisionInput`,
  human ratification gate on `promote`/`publish`, and canonical SHA-256 `content_digest_sha256`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from .mcp_workspace_models import (
    EpistemicCertainty,
    EpistemicVerdict,
    MeasurementState,
    ResearchObjectKind,
    SynthEntityRef,
    VisibilityPolicy,
    VisibilityScope,
    WorkspaceMcpError,
    canonical_json_str,
    canonical_sha256_hex,
    loads_strict_json,
    parse_evidence_relation,
)

__all__ = (
    "DECISION_BRIDGE_SCHEMA_VERSION", "JOB_RUN_BINDING_SCHEMA_VERSION",
    "CostMeasurement", "DecisionBridge", "EvidenceBinding", "JobRunBinding", "MetricMeasurement", "SupervisionInput",
)

JOB_RUN_BINDING_SCHEMA_VERSION: Final = "synth.job.run_binding.v1"
DECISION_BRIDGE_SCHEMA_VERSION: Final = "synth.decision.bridge.v1"
_SHA256_HEX_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_DECISION_STATES: Final = frozenset({"proposed", "ratified", "rejected", "superseded", "revoked", "deferred"})
_DECISION_VERDICTS: Final = frozenset({"approve", "reject", "promote", "publish", "defer", "revise", "abort", "continue"})
_HUMAN_GATED_VERDICTS: Final = frozenset({"promote", "publish"})
_DECIDED_BY_KINDS: Final = frozenset({"human", "agent", "system", "policy"})
_SUPERVISION_KINDS: Final = frozenset({"belief", "lever", "directive", "policy"})
_COST_KEYS: Final = frozenset({"state", "unit", "amount", "unavailable_reason"})
_METRIC_KEYS: Final = frozenset({"name", "unit", "state", "value", "unavailable_reason"})
_JOB_BINDING_KEYS: Final = frozenset(
    {"schema_version", "job_id", "public_run_id", "provider", "spec_digest_sha256", "attempt", "generation", "bound_at_utc"}
)
_SUPERVISION_KEYS: Final = frozenset(
    {"kind", "schema_version", "record_id", "revision", "snapshot_digest_sha256", "lever_mutates_state", "lever_spend_usd_micros", "lever_visibility_target"}
)
_DECISION_KEYS: Final = frozenset(
    {"schema_version", "decision_id", "state", "verdict", "title", "rationale", "decided_by_kind", "target_refs", "evidence_bindings", "supervision_inputs", "provenance", "visibility", "content_digest_sha256"}
)


def _require_str(raw: Mapping[str, Any], key: str, *, code: str = "invalid_field") -> str:
    val = raw.get(key)
    if not isinstance(val, str) or not val.strip():
        raise WorkspaceMcpError(code, f"{key} must be a non-empty string")
    return val


def _require_pos_int(raw: Mapping[str, Any], key: str, *, code: str = "invalid_field") -> int:
    val = raw.get(key)
    if type(val) is not int or val < 1:
        raise WorkspaceMcpError(code, f"{key} must be a positive int")
    return val


def _require_sha256(raw: Mapping[str, Any], key: str) -> str:
    val = raw.get(key)
    if not isinstance(val, str) or not _SHA256_HEX_RE.fullmatch(val):
        raise WorkspaceMcpError("invalid_field", f"{key} must be 64 lowercase hex chars")
    return val


def _require_utc(raw: Mapping[str, Any], key: str) -> str:
    val = _require_str(raw, key)
    try:
        normalized = val.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise WorkspaceMcpError("invalid_timestamp", f"{key} must be RFC3339 UTC") from exc
    if parsed.tzinfo is None:
        raise WorkspaceMcpError("invalid_timestamp", f"{key} must include timezone")
    return val


def _require_mapping(raw: object, allowed: frozenset[str], label: str, *, code: str = "invalid_field") -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise WorkspaceMcpError(code, f"{label} must be an object")
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise WorkspaceMcpError("unknown_fields", f"unknown {label} fields: {', '.join(unknown)}")
    return raw


def _require_seq(raw: Mapping[str, Any], key: str, *, default: Sequence[Any] | None = None) -> Sequence[Any]:
    val = raw.get(key, default)
    if not isinstance(val, Sequence) or isinstance(val, (str, bytes)):
        raise WorkspaceMcpError("invalid_field", f"{key} must be a list")
    return val


@dataclass(frozen=True, slots=True)
class CostMeasurement:
    """Canonical `CostMeasurement` (`state`, `unit`, `amount`, `unavailable_reason`)."""

    state: MeasurementState
    unit: str
    amount: int | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, MeasurementState):
            raise WorkspaceMcpError("invalid_measurement", "state must be MeasurementState")
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise WorkspaceMcpError("invalid_measurement", "unit must be a non-empty string")
        if self.state is MeasurementState.UNAVAILABLE:
            if self.amount is not None:
                raise WorkspaceMcpError("missing_measurement_coercion", "unavailable cost must have amount=null")
            if not isinstance(self.unavailable_reason, str) or not self.unavailable_reason.strip():
                raise WorkspaceMcpError("invalid_measurement", "unavailable cost requires unavailable_reason")
        else:
            if type(self.amount) is not int or self.amount < 0:
                raise WorkspaceMcpError("invalid_measurement", "measured cost amount must be a non-negative int")
            if self.unavailable_reason is not None:
                raise WorkspaceMcpError("invalid_measurement", "measured cost must have unavailable_reason=null")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CostMeasurement:
        obj = _require_mapping(raw, _COST_KEYS, "cost_measurement", code="invalid_measurement")
        state_raw = obj.get("state")
        if state_raw not in (MeasurementState.MEASURED.value, MeasurementState.UNAVAILABLE.value):
            raise WorkspaceMcpError("invalid_measurement", f"unknown cost measurement state {state_raw!r}")
        return cls(
            state=MeasurementState(state_raw),
            unit=_require_str(obj, "unit", code="invalid_measurement"),
            amount=obj.get("amount"),
            unavailable_reason=obj.get("unavailable_reason"),
        )

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> CostMeasurement:
        return cls.from_dict(loads_strict_json(raw_json, field="cost_measurement"))

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state.value, "unit": self.unit, "amount": self.amount, "unavailable_reason": self.unavailable_reason}

    to_wire = to_dict

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_dict())


@dataclass(frozen=True, slots=True)
class MetricMeasurement:
    """Canonical `MetricMeasurement` (`name`, `unit`, `state`, `value`, `unavailable_reason`)."""

    name: str
    unit: str
    state: MeasurementState
    value: int | float | None = None
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip() or not isinstance(self.unit, str) or not self.unit.strip():
            raise WorkspaceMcpError("invalid_measurement", "metric name and unit must be non-empty strings")
        if not isinstance(self.state, MeasurementState):
            raise WorkspaceMcpError("invalid_measurement", "state must be MeasurementState")
        if self.state is MeasurementState.UNAVAILABLE:
            if self.value is not None:
                raise WorkspaceMcpError("missing_measurement_coercion", "unavailable metric must have value=null")
            if not isinstance(self.unavailable_reason, str) or not self.unavailable_reason.strip():
                raise WorkspaceMcpError("invalid_measurement", "unavailable metric requires unavailable_reason")
        else:
            if isinstance(self.value, bool) or not isinstance(self.value, (int, float)) or not math.isfinite(self.value):
                raise WorkspaceMcpError("invalid_measurement", "measured metric requires a finite numeric value")
            if self.unavailable_reason is not None:
                raise WorkspaceMcpError("invalid_measurement", "measured metric must have unavailable_reason=null")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MetricMeasurement:
        obj = _require_mapping(raw, _METRIC_KEYS, "metric_measurement", code="invalid_measurement")
        state_raw = obj.get("state")
        if state_raw not in (MeasurementState.MEASURED.value, MeasurementState.UNAVAILABLE.value):
            raise WorkspaceMcpError("invalid_measurement", f"unknown metric measurement state {state_raw!r}")
        return cls(
            name=_require_str(obj, "name", code="invalid_measurement"),
            unit=_require_str(obj, "unit", code="invalid_measurement"),
            state=MeasurementState(state_raw),
            value=obj.get("value"),
            unavailable_reason=obj.get("unavailable_reason"),
        )

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> MetricMeasurement:
        return cls.from_dict(loads_strict_json(raw_json, field="metric_measurement"))

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "unit": self.unit, "state": self.state.value, "value": self.value, "unavailable_reason": self.unavailable_reason}

    to_wire = to_dict

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_dict())


@dataclass(frozen=True, slots=True)
class JobRunBinding:
    """Canonical `synth.job.run_binding.v1` binding local `job_<ulid>` to Cloud `run_<22-b64url>`."""

    job_id: str
    public_run_id: str
    provider: str
    spec_digest_sha256: str
    attempt: int
    generation: int
    bound_at_utc: str
    schema_version: str = JOB_RUN_BINDING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != JOB_RUN_BINDING_SCHEMA_VERSION:
            raise WorkspaceMcpError("invalid_schema_version", f"expected {JOB_RUN_BINDING_SCHEMA_VERSION!r}")
        SynthEntityRef(entity_id=self.job_id, kind=ResearchObjectKind.JOB.value)
        SynthEntityRef(entity_id=self.public_run_id, kind="public_run")
        if not isinstance(self.provider, str) or not self.provider.strip():
            raise WorkspaceMcpError("invalid_field", "provider must be a non-empty string")
        if not isinstance(self.spec_digest_sha256, str) or not _SHA256_HEX_RE.fullmatch(self.spec_digest_sha256):
            raise WorkspaceMcpError("invalid_field", "spec_digest_sha256 must be 64 lowercase hex chars")
        if type(self.attempt) is not int or self.attempt < 1 or type(self.generation) is not int or self.generation < 1:
            raise WorkspaceMcpError("invalid_field", "attempt and generation must be positive ints")
        _require_utc({"bound_at_utc": self.bound_at_utc}, "bound_at_utc")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> JobRunBinding:
        obj = _require_mapping(raw, _JOB_BINDING_KEYS, "job_run_binding")
        return cls(
            schema_version=str(obj.get("schema_version") or ""),
            job_id=str(obj.get("job_id") or ""),
            public_run_id=str(obj.get("public_run_id") or ""),
            provider=_require_str(obj, "provider"),
            spec_digest_sha256=_require_sha256(obj, "spec_digest_sha256"),
            attempt=_require_pos_int(obj, "attempt"),
            generation=_require_pos_int(obj, "generation"),
            bound_at_utc=_require_utc(obj, "bound_at_utc"),
        )

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> JobRunBinding:
        return cls.from_dict(loads_strict_json(raw_json, field="job_run_binding"))

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("schema_version", "job_id", "public_run_id", "provider", "spec_digest_sha256", "attempt", "generation", "bound_at_utc")}

    to_wire = to_dict

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_dict())


@dataclass(frozen=True, slots=True)
class EvidenceBinding:
    """Typed evidence link carried inside `DecisionBridge` without epistemic coercion."""

    ref: SynthEntityRef
    relation: EpistemicVerdict
    epistemic_state: EpistemicCertainty

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> EvidenceBinding:
        obj = _require_mapping(raw, frozenset({"ref", "relation", "epistemic_state"}), "evidence_binding")
        ref = SynthEntityRef.from_dict(obj.get("ref"))  # type: ignore[arg-type]
        relation = parse_evidence_relation(obj.get("relation"))
        state_raw = _require_str(obj, "epistemic_state", code="invalid_certainty")
        try:
            epistemic_state = EpistemicCertainty(state_raw)
        except ValueError as exc:
            raise WorkspaceMcpError("invalid_certainty", f"unknown epistemic_state {state_raw!r}") from exc
        return cls(ref=ref, relation=relation, epistemic_state=epistemic_state)

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref.to_object_ref_dict(), "relation": self.relation.value, "epistemic_state": self.epistemic_state.value}


@dataclass(frozen=True, slots=True)
class SupervisionInput:
    """Typed belief/lever supervision input referenced by `DecisionBridge`."""

    kind: str
    schema_version: str
    record_id: str
    revision: int
    snapshot_digest_sha256: str
    lever_mutates_state: bool = False
    lever_spend_usd_micros: int | None = None
    lever_visibility_target: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _SUPERVISION_KINDS:
            raise WorkspaceMcpError("invalid_field", f"unknown supervision input kind {self.kind!r}")
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise WorkspaceMcpError("invalid_schema_version", "supervision input schema_version is required")
        if not isinstance(self.record_id, str) or not self.record_id.strip():
            raise WorkspaceMcpError("invalid_field", "supervision input record_id is required")
        if type(self.revision) is not int or self.revision < 1:
            raise WorkspaceMcpError("invalid_revision", "supervision input revision must be a positive int")
        if not _SHA256_HEX_RE.fullmatch(self.snapshot_digest_sha256):
            raise WorkspaceMcpError("invalid_field", "snapshot_digest_sha256 must be 64 lowercase hex chars")
        if type(self.lever_mutates_state) is not bool:
            raise WorkspaceMcpError("invalid_field", "lever_mutates_state must be a bool")
        if self.lever_spend_usd_micros is not None and (type(self.lever_spend_usd_micros) is not int or self.lever_spend_usd_micros < 0):
            raise WorkspaceMcpError("invalid_field", "lever_spend_usd_micros must be a non-negative int")
        if self.lever_visibility_target is not None:
            try:
                VisibilityScope(self.lever_visibility_target)
            except ValueError as exc:
                raise WorkspaceMcpError("invalid_visibility", f"unknown lever_visibility_target {self.lever_visibility_target!r}") from exc

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SupervisionInput:
        obj = _require_mapping(raw, _SUPERVISION_KEYS, "supervision_input")
        mutates = obj.get("lever_mutates_state", False)
        if type(mutates) is not bool:
            raise WorkspaceMcpError("invalid_field", "lever_mutates_state must be a bool")
        return cls(
            kind=_require_str(obj, "kind"),
            schema_version=_require_str(obj, "schema_version", code="invalid_schema_version"),
            record_id=_require_str(obj, "record_id"),
            revision=_require_pos_int(obj, "revision", code="invalid_revision"),
            snapshot_digest_sha256=_require_sha256(obj, "snapshot_digest_sha256"),
            lever_mutates_state=mutates,
            lever_spend_usd_micros=obj.get("lever_spend_usd_micros"),
            lever_visibility_target=obj.get("lever_visibility_target"),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {k: getattr(self, k) for k in ("kind", "schema_version", "record_id", "revision", "snapshot_digest_sha256", "lever_mutates_state")}
        if self.lever_spend_usd_micros is not None:
            out["lever_spend_usd_micros"] = self.lever_spend_usd_micros
        if self.lever_visibility_target is not None:
            out["lever_visibility_target"] = self.lever_visibility_target
        return out


@dataclass(frozen=True, slots=True)
class DecisionBridge:
    """Canonical `synth.decision.bridge.v1` envelope with human ratification gate."""

    decision_id: str
    state: str
    verdict: str
    title: str
    rationale: str
    decided_by_kind: str
    target_refs: tuple[SynthEntityRef, ...]
    evidence_bindings: tuple[EvidenceBinding, ...]
    supervision_inputs: tuple[SupervisionInput, ...]
    provenance: dict[str, Any]
    visibility: VisibilityPolicy
    content_digest_sha256: str
    schema_version: str = DECISION_BRIDGE_SCHEMA_VERSION

    @staticmethod
    def _semantic_dict(
        decision_id: str, state: str, verdict: str, title: str, rationale: str, decided_by_kind: str,
        target_refs: Sequence[SynthEntityRef], evidence_bindings: Sequence[EvidenceBinding],
        supervision_inputs: Sequence[SupervisionInput], provenance: Mapping[str, Any], visibility: VisibilityPolicy,
    ) -> dict[str, Any]:
        return {
            "schema_version": DECISION_BRIDGE_SCHEMA_VERSION,
            "decision_id": decision_id,
            "state": state,
            "verdict": verdict,
            "title": title,
            "rationale": rationale,
            "decided_by_kind": decided_by_kind,
            "target_refs": [ref.to_object_ref_dict() for ref in target_refs],
            "evidence_bindings": [item.to_dict() for item in evidence_bindings],
            "supervision_inputs": [item.to_dict() for item in supervision_inputs],
            "provenance": dict(provenance),
            "visibility": visibility.to_wire(),
        }

    @classmethod
    def create(
        cls, *, decision_id: str, state: str, verdict: str, title: str, rationale: str, decided_by_kind: str,
        target_refs: Sequence[SynthEntityRef], evidence_bindings: Sequence[EvidenceBinding],
        supervision_inputs: Sequence[SupervisionInput], provenance: Mapping[str, Any], visibility: VisibilityPolicy,
        declared_digest_sha256: str | None = None,
    ) -> DecisionBridge:
        SynthEntityRef(entity_id=decision_id, kind=ResearchObjectKind.DECISION.value)
        if state not in _DECISION_STATES or decided_by_kind not in _DECIDED_BY_KINDS:
            raise WorkspaceMcpError("invalid_field", f"invalid decision state={state!r} or decided_by_kind={decided_by_kind!r}")
        if verdict not in _DECISION_VERDICTS:
            raise WorkspaceMcpError("invalid_verdict", f"unknown decision verdict {verdict!r}")
        if not title.strip() or not rationale.strip() or not target_refs:
            raise WorkspaceMcpError("invalid_field", "decision requires non-empty title, rationale, and target_refs")
        # Human ratification gate runs before digest check so unauthorized agent ratifications always yield permission_denied.
        if state == "ratified" and verdict in _HUMAN_GATED_VERDICTS and decided_by_kind != "human":
            raise WorkspaceMcpError("permission_denied", f"ratifying {verdict!r} requires decided_by_kind='human', got {decided_by_kind!r}")
        targets, evidences, supervisions, prov = tuple(target_refs), tuple(evidence_bindings), tuple(supervision_inputs), dict(provenance)
        computed = canonical_sha256_hex(
            cls._semantic_dict(decision_id, state, verdict, title, rationale, decided_by_kind, targets, evidences, supervisions, prov, visibility)
        )
        if declared_digest_sha256 is not None and declared_digest_sha256 != computed:
            raise WorkspaceMcpError("digest_mismatch", f"declared content_digest_sha256 {declared_digest_sha256!r} != computed {computed!r}")
        return cls(decision_id, state, verdict, title, rationale, decided_by_kind, targets, evidences, supervisions, prov, visibility, computed)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> DecisionBridge:
        obj = _require_mapping(raw, _DECISION_KEYS, "decision_bridge")
        if obj.get("schema_version") != DECISION_BRIDGE_SCHEMA_VERSION:
            raise WorkspaceMcpError("invalid_schema_version", f"expected {DECISION_BRIDGE_SCHEMA_VERSION!r}")
        provenance = obj.get("provenance")
        if not isinstance(provenance, Mapping):
            raise WorkspaceMcpError("invalid_field", "provenance must be an object")
        declared_digest = obj.get("content_digest_sha256")
        if declared_digest is not None and not isinstance(declared_digest, str):
            raise WorkspaceMcpError("digest_mismatch", "content_digest_sha256 must be a string")
        return cls.create(
            decision_id=str(obj.get("decision_id") or ""),
            state=_require_str(obj, "state"),
            verdict=_require_str(obj, "verdict", code="invalid_verdict"),
            title=_require_str(obj, "title"),
            rationale=_require_str(obj, "rationale"),
            decided_by_kind=_require_str(obj, "decided_by_kind"),
            target_refs=[SynthEntityRef.from_dict(item) for item in _require_seq(obj, "target_refs")],
            evidence_bindings=[EvidenceBinding.from_dict(item) for item in _require_seq(obj, "evidence_bindings", default=())],
            supervision_inputs=[SupervisionInput.from_dict(item) for item in _require_seq(obj, "supervision_inputs", default=())],
            provenance=provenance,
            visibility=VisibilityPolicy.from_dict(obj.get("visibility")),  # type: ignore[arg-type]
            declared_digest_sha256=declared_digest,
        )

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> DecisionBridge:
        return cls.from_dict(loads_strict_json(raw_json, field="decision_bridge"))

    def to_dict(self) -> dict[str, Any]:
        out = self._semantic_dict(
            self.decision_id, self.state, self.verdict, self.title, self.rationale, self.decided_by_kind,
            self.target_refs, self.evidence_bindings, self.supervision_inputs, self.provenance, self.visibility,
        )
        out["content_digest_sha256"] = self.content_digest_sha256
        return out

    to_wire = to_dict

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_dict())
