"""Canonical local `synth.research.object.v1` ontology & visibility models for `serve-mcp`."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from . import mcp_flow_lanes
from .redact import redact

if TYPE_CHECKING:
    from .mcp_ontology_conformance import (
        DECISION_BRIDGE_SCHEMA_VERSION,
        JOB_RUN_BINDING_SCHEMA_VERSION,
        CostMeasurement,
        DecisionBridge,
        EvidenceBinding,
        JobRunBinding,
        MetricMeasurement,
        SupervisionInput,
    )

__all__ = (
    "DECISION_BRIDGE_SCHEMA_VERSION", "ENTITY_REF_SCHEMA_VERSION",
    "JOB_RUN_BINDING_SCHEMA_VERSION", "KIND_PREFIX",
    "PREFIX_TO_KIND", "RESEARCH_OBJECT_SCHEMA_VERSION",
    "VISIBILITY_RANK", "CostMeasurement",
    "DecisionBridge", "EpistemicCertainty",
    "EpistemicVerdict", "EvidenceBinding",
    "JobRunBinding", "MeasurementState",
    "MetricMeasurement", "NotebookBlockProjection",
    "ProofReceiptEvidence", "ProofReceiptProjection",
    "ResearchObjectEnvelope", "ResearchObjectKind",
    "SupervisionInput", "SynthEntityRef",
    "VisibilityPolicy", "VisibilityScope",
    "WorkspaceMcpError", "WorkspaceProfile",
    "canonical_json_str", "canonical_sha256_hex",
    "loads_strict_json", "parse_evidence_relation",
    "validate_visibility_transition",
)

ENTITY_REF_SCHEMA_VERSION: Final = "synth.entity.ref.v1"
RESEARCH_OBJECT_SCHEMA_VERSION: Final = "synth.research.object.v1"
_ULID_RE: Final = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_PUBLIC_RUN_RE: Final = re.compile(r"^run_[A-Za-z0-9_-]{22}$")
_SHA256_HEX_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_PUBLIC_RUN_KINDS: Final = frozenset({"public_run", "cloud_run"})


def canonical_json_str(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def canonical_sha256_hex(value: object) -> str:
    return hashlib.sha256(canonical_json_str(value).encode("utf-8")).hexdigest()


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise WorkspaceMcpError("duplicate_json_key", f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def loads_strict_json(raw_json: str | bytes, *, field: str = "payload") -> Any:
    """Parse JSON fail-closed, rejecting duplicate keys and NaN/Infinity constants."""
    if isinstance(raw_json, bytes):
        try:
            text = raw_json.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorkspaceMcpError("invalid_json", f"{field}: invalid UTF-8 JSON") from exc
    elif isinstance(raw_json, str):
        text = raw_json
    else:
        raise WorkspaceMcpError("invalid_json", f"{field}: JSON input must be str or bytes")

    def _reject_constant(token: str) -> Any:
        raise WorkspaceMcpError("invalid_json", f"{field}: non-standard JSON constant {token!r} is forbidden")

    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_constant,
        )
    except WorkspaceMcpError:
        raise
    except json.JSONDecodeError as exc:
        raise WorkspaceMcpError("invalid_json", f"{field}: invalid JSON: {exc.msg}") from exc


class WorkspaceMcpError(ValueError):
    """Typed fail-closed error for local workspace MCP projection and routing."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message

    def to_wire(self) -> dict[str, Any]:
        clean, _ = redact(self.message)
        return {"ok": False, "code": self.code, "stage": "workspace_mcp", "cause": clean}


class ResearchObjectKind(StrEnum):
    QUESTION = "question"
    IDEA = "idea"
    SOURCE = "source"
    EXPERIMENT = "experiment"
    RESULT = "result"
    PROOF = "proof"
    JOB = "job"
    DECISION = "decision"
    RESEARCH_NOTE = "research_note"
    CONTRIBUTION = "contribution"


KIND_PREFIX: Final[dict[ResearchObjectKind, str]] = {
    ResearchObjectKind.QUESTION: "qst",
    ResearchObjectKind.IDEA: "ida",
    ResearchObjectKind.SOURCE: "src",
    ResearchObjectKind.EXPERIMENT: "exp",
    ResearchObjectKind.RESULT: "res",
    ResearchObjectKind.PROOF: "prf",
    ResearchObjectKind.JOB: "job",
    ResearchObjectKind.DECISION: "dec",
    ResearchObjectKind.RESEARCH_NOTE: "not",
    ResearchObjectKind.CONTRIBUTION: "cnt",
}
PREFIX_TO_KIND: Final[dict[str, ResearchObjectKind]] = {v: k for k, v in KIND_PREFIX.items()}


class EpistemicVerdict(StrEnum):
    SUPPORTS = "supports"
    REFUTES = "refutes"
    INCONCLUSIVE = "inconclusive"
    TESTS_ASSUMPTION = "tests_assumption"
    SUPERSEDED_BY = "superseded_by"


def parse_evidence_relation(raw: object) -> EpistemicVerdict:
    """Parse canonical evidence relation, refusing legacy 'contrary' coercion fail-closed."""
    if not isinstance(raw, str):
        raise WorkspaceMcpError("invalid_verdict", f"evidence relation must be a string, got {type(raw).__name__}")
    if raw == "contrary":
        raise WorkspaceMcpError(
            "coercion_forbidden",
            "legacy 'contrary' evidence relation cannot be coerced; use 'refutes' or 'inconclusive'",
        )
    try:
        return EpistemicVerdict(raw)
    except ValueError as exc:
        raise WorkspaceMcpError("invalid_verdict", f"unknown evidence relation {raw!r}") from exc


class EpistemicCertainty(StrEnum):
    ABSENT = "absent"
    PENDING = "pending"
    IN_DOUBT = "in_doubt"
    BLOCKED = "blocked"
    FAILED = "failed"
    TERMINAL = "terminal"


class MeasurementState(StrEnum):
    MEASURED = "measured"
    UNAVAILABLE = "unavailable"


class VisibilityScope(StrEnum):
    PRIVATE_LOCAL = "private_local"
    WORKSPACE = "workspace"
    TEAM_SHARED = "team_shared"
    PUBLIC_CHQ = "public_chq"


VISIBILITY_RANK: Final[dict[VisibilityScope, int]] = {
    VisibilityScope.PRIVATE_LOCAL: 0,
    VisibilityScope.WORKSPACE: 1,
    VisibilityScope.TEAM_SHARED: 2,
    VisibilityScope.PUBLIC_CHQ: 3,
}


def validate_visibility_transition(
    current: VisibilityScope,
    target: VisibilityScope,
    *,
    explicit_visibility_promotion: bool = False,
    promotion_decision: Mapping[str, Any] | None = None,
    require_human_decision: bool = False,
) -> None:
    """Enforce monotonic visibility: same-or-downgrade allowed; escalation requires explicit promotion."""
    if not isinstance(current, VisibilityScope) or not isinstance(target, VisibilityScope):
        raise WorkspaceMcpError("invalid_visibility", "visibility scopes must be VisibilityScope")
    if VISIBILITY_RANK[target] <= VISIBILITY_RANK[current]:
        return
    if not explicit_visibility_promotion:
        raise WorkspaceMcpError(
            "visibility_escalation_denied",
            f"cannot escalate visibility from {current.value} to {target.value} "
            "without explicit_visibility_promotion=True",
        )
    if (require_human_decision or promotion_decision is not None) and (
        not isinstance(promotion_decision, Mapping) or promotion_decision.get("decided_by_kind") != "human"
    ):
        raise WorkspaceMcpError(
            "visibility_escalation_denied",
            "visibility escalation requires a human Decision (decided_by_kind='human')",
        )


@dataclass(frozen=True, slots=True)
class SynthEntityRef:
    """Typed entity identity binding local ULID Research Objects or Cloud `PublicRunID`s."""

    entity_id: str
    kind: str
    revision: int | None = None
    content_digest_sha256: str | None = None
    schema_version: str = ENTITY_REF_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != ENTITY_REF_SCHEMA_VERSION:
            raise WorkspaceMcpError(
                "invalid_schema_version",
                f"expected schema_version {ENTITY_REF_SCHEMA_VERSION!r}, got {self.schema_version!r}",
            )
        if not isinstance(self.entity_id, str) or not self.entity_id:
            raise WorkspaceMcpError("invalid_id", "entity_id must be a non-empty typed ID")
        if self.kind in _PUBLIC_RUN_KINDS:
            if self.kind == "cloud_run":
                object.__setattr__(self, "kind", "public_run")
            if not _PUBLIC_RUN_RE.fullmatch(self.entity_id):
                raise WorkspaceMcpError("invalid_id", f"public_run requires run_<22-base64url>, got {self.entity_id!r}")
        else:
            try:
                obj_kind = ResearchObjectKind(self.kind)
            except ValueError as exc:
                raise WorkspaceMcpError("invalid_id", f"unknown entity kind {self.kind!r}") from exc
            prefix = f"{KIND_PREFIX[obj_kind]}_"
            if not self.entity_id.startswith(prefix) or not _ULID_RE.fullmatch(self.entity_id[len(prefix) :]):
                raise WorkspaceMcpError(
                    "invalid_id", f"{self.kind} entity_id must match {prefix}<26-crockford-base32>"
                )
        if self.revision is not None and (type(self.revision) is not int or self.revision < 1):
            raise WorkspaceMcpError("invalid_revision", "revision must be a positive int")
        if self.content_digest_sha256 is not None and (
            not isinstance(self.content_digest_sha256, str)
            or not _SHA256_HEX_RE.fullmatch(self.content_digest_sha256)
        ):
            raise WorkspaceMcpError("invalid_id", "content_digest_sha256 must be 64 lowercase hex chars")

    @classmethod
    def parse(cls, raw: Mapping[str, Any]) -> SynthEntityRef:
        if not isinstance(raw, Mapping):
            raise WorkspaceMcpError("invalid_id", "entity ref must be an object")
        allowed = {"schema_version", "entity_id", "object_id", "kind", "revision", "content_digest_sha256"}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise WorkspaceMcpError("unknown_fields", f"unknown entity ref fields: {', '.join(unknown)}")
        schema_version = raw.get("schema_version", ENTITY_REF_SCHEMA_VERSION)
        if not isinstance(schema_version, str):
            raise WorkspaceMcpError("invalid_schema_version", "schema_version must be a string")
        eid = raw.get("entity_id")
        oid = raw.get("object_id")
        if eid is not None and oid is not None and eid != oid:
            raise WorkspaceMcpError("invalid_id", "conflicting entity_id and object_id values")
        entity_id = eid if eid is not None else oid
        if not isinstance(entity_id, str) or not entity_id:
            raise WorkspaceMcpError("invalid_id", "entity_id must be a non-empty typed ID")
        kind = raw.get("kind")
        if not isinstance(kind, str) or not kind:
            raise WorkspaceMcpError("invalid_id", "kind must be a non-empty string")
        return cls(
            entity_id=entity_id,
            kind=kind,
            revision=raw.get("revision"),
            content_digest_sha256=raw.get("content_digest_sha256"),
            schema_version=schema_version,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SynthEntityRef:
        return cls.parse(raw)

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> SynthEntityRef:
        parsed = loads_strict_json(raw_json, field="entity_ref")
        return cls.from_dict(parsed)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "entity_id": self.entity_id,
            "kind": self.kind,
        }
        if self.revision is not None:
            out["revision"] = self.revision
        if self.content_digest_sha256 is not None:
            out["content_digest_sha256"] = self.content_digest_sha256
        return out

    def to_wire(self) -> dict[str, Any]:
        return self.to_dict()

    def to_object_ref_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"object_id": self.entity_id, "kind": self.kind}
        if self.revision is not None:
            out["revision"] = self.revision
        if self.content_digest_sha256 is not None:
            out["content_digest_sha256"] = self.content_digest_sha256
        return out

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_dict())


@dataclass(frozen=True, slots=True)
class VisibilityPolicy:
    """Monotonic visibility & capability policy carried by every object and event."""

    visibility: VisibilityScope
    owner_profile_id: str
    workspace_id: str
    required_capabilities: tuple[str, ...] = ("event_subscribe",)
    allowed_profiles: tuple[str, ...] = ()
    redaction_tier: str = "secret_redacted"

    def __post_init__(self) -> None:
        if not isinstance(self.visibility, VisibilityScope):
            raise WorkspaceMcpError("invalid_visibility", "visibility must be VisibilityScope")
        if not self.owner_profile_id.strip() or not self.workspace_id.strip():
            raise WorkspaceMcpError("invalid_visibility", "owner_profile_id and workspace_id are required")
        if not self.required_capabilities:
            raise WorkspaceMcpError("invalid_visibility", "required_capabilities must be non-empty")

    @property
    def rank(self) -> int:
        return VISIBILITY_RANK[self.visibility]

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> VisibilityPolicy:
        if not isinstance(raw, Mapping):
            raise WorkspaceMcpError("invalid_visibility", "visibility policy must be an object")
        allowed = {
            "visibility",
            "owner_profile_id",
            "workspace_id",
            "required_capabilities",
            "allowed_profiles",
            "redaction_tier",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise WorkspaceMcpError("unknown_fields", f"unknown visibility fields: {', '.join(unknown)}")
        vis_raw = raw.get("visibility")
        if not isinstance(vis_raw, str):
            raise WorkspaceMcpError("invalid_visibility", "visibility must be a string")
        try:
            vis = VisibilityScope(vis_raw)
        except ValueError as exc:
            raise WorkspaceMcpError("invalid_visibility", f"unknown visibility scope {vis_raw!r}") from exc
        owner = raw.get("owner_profile_id")
        ws_id = raw.get("workspace_id")
        if not isinstance(owner, str) or not isinstance(ws_id, str):
            raise WorkspaceMcpError("invalid_visibility", "owner_profile_id and workspace_id must be strings")
        req_caps = raw.get("required_capabilities", ("event_subscribe",))
        if not isinstance(req_caps, Sequence) or isinstance(req_caps, (str, bytes)) or not all(
            isinstance(c, str) and c.strip() for c in req_caps
        ):
            raise WorkspaceMcpError("invalid_visibility", "required_capabilities must be a list of strings")
        allowed_profs = raw.get("allowed_profiles", ())
        if not isinstance(allowed_profs, Sequence) or isinstance(allowed_profs, (str, bytes)) or not all(
            isinstance(p, str) and p.strip() for p in allowed_profs
        ):
            raise WorkspaceMcpError("invalid_visibility", "allowed_profiles must be a list of strings")
        tier = raw.get("redaction_tier", "secret_redacted")
        if not isinstance(tier, str) or not tier.strip():
            raise WorkspaceMcpError("invalid_visibility", "redaction_tier must be a non-empty string")
        return cls(
            visibility=vis,
            owner_profile_id=owner,
            workspace_id=ws_id,
            required_capabilities=tuple(req_caps),
            allowed_profiles=tuple(allowed_profs),
            redaction_tier=tier,
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "visibility": self.visibility.value,
            "owner_profile_id": self.owner_profile_id,
            "workspace_id": self.workspace_id,
            "required_capabilities": list(self.required_capabilities),
            "allowed_profiles": list(self.allowed_profiles),
            "redaction_tier": self.redaction_tier,
        }


@dataclass(frozen=True, slots=True)
class WorkspaceProfile:
    """Per-profile authorization context checked before object reads, event queues, and projections."""

    profile_id: str
    workspace_id: str
    allowed_visibilities: frozenset[VisibilityScope]
    approved_capabilities: frozenset[str]
    allowed_roles: frozenset[str] = frozenset()
    revoked: bool = False

    def permits(self, policy: VisibilityPolicy, *, require_capability: str | None = None) -> bool:
        if self.revoked:
            return False
        if require_capability is not None and require_capability not in self.approved_capabilities:
            return False
        if policy.visibility not in self.allowed_visibilities:
            return False
        if policy.visibility is VisibilityScope.PRIVATE_LOCAL:
            if self.profile_id != policy.owner_profile_id and self.profile_id not in policy.allowed_profiles:
                return False
        elif policy.visibility is VisibilityScope.WORKSPACE and self.workspace_id != policy.workspace_id:
            return False
        if not set(policy.required_capabilities).issubset(self.approved_capabilities):
            return False
        return not (
            policy.allowed_profiles
            and self.profile_id not in policy.allowed_profiles
            and self.profile_id != policy.owner_profile_id
        )


def _validate_measurement(item: Mapping[str, Any]) -> None:
    state = item.get("state")
    if state not in (MeasurementState.MEASURED.value, MeasurementState.UNAVAILABLE.value):
        raise WorkspaceMcpError("invalid_measurement", f"unknown measurement state {state!r}")
    if state == MeasurementState.UNAVAILABLE.value:
        if item.get("value") is not None or item.get("amount") is not None:
            raise WorkspaceMcpError("missing_measurement_coercion", "unavailable measurement must have value=null")
        reason = item.get("unavailable_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise WorkspaceMcpError("invalid_measurement", "unavailable measurement requires unavailable_reason")
    else:
        val = item.get("value")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            raise WorkspaceMcpError("invalid_measurement", "measured metric requires finite numeric value")


@dataclass(frozen=True, slots=True)
class ResearchObjectEnvelope:
    """Canonical `synth.research.object.v1` envelope with content-addressed digest."""

    object_id: str
    kind: ResearchObjectKind
    revision: int
    parent_revision_digest: str | None
    state: str
    verdict: EpistemicVerdict | None
    certainty: EpistemicCertainty
    visibility: VisibilityPolicy
    payload: dict[str, Any]
    provenance: dict[str, Any]
    content_digest_sha256: str
    telemetry: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        *,
        object_id: str,
        kind: ResearchObjectKind,
        revision: int,
        parent_revision_digest: str | None,
        state: str,
        visibility: VisibilityPolicy,
        payload: Mapping[str, Any],
        provenance: Mapping[str, Any],
        verdict: EpistemicVerdict | None = None,
        certainty: EpistemicCertainty = EpistemicCertainty.PENDING,
        telemetry: Mapping[str, Any] | None = None,
        prior: ResearchObjectEnvelope | None = None,
        explicit_visibility_promotion: bool = False,
        promotion_decision: Mapping[str, Any] | None = None,
    ) -> ResearchObjectEnvelope:
        SynthEntityRef(entity_id=object_id, kind=kind.value, revision=revision)
        if revision == 1 and parent_revision_digest is not None:
            raise WorkspaceMcpError("invalid_revision", "revision 1 must have parent_revision_digest=None")
        if revision > 1:
            if parent_revision_digest is None or not _SHA256_HEX_RE.fullmatch(parent_revision_digest):
                raise WorkspaceMcpError("invalid_revision", "revision > 1 requires 64-hex parent_revision_digest")
            if prior is not None:
                if prior.object_id != object_id or prior.kind != kind:
                    raise WorkspaceMcpError("invalid_revision", "prior object mismatch")
                if revision != prior.revision + 1 or parent_revision_digest != prior.content_digest_sha256:
                    raise WorkspaceMcpError("invalid_revision", "parent_revision_digest does not match prior revision")
                validate_visibility_transition(
                    prior.visibility.visibility,
                    visibility.visibility,
                    explicit_visibility_promotion=explicit_visibility_promotion,
                    promotion_decision=promotion_decision,
                    require_human_decision=True,
                )
        if verdict is not None and not isinstance(verdict, EpistemicVerdict):
            raise WorkspaceMcpError("invalid_verdict", f"unknown epistemic verdict {verdict!r}")
        if not isinstance(certainty, EpistemicCertainty):
            raise WorkspaceMcpError("invalid_certainty", f"unknown epistemic certainty {certainty!r}")
        payload_dict = dict(payload)
        if "metrics" in payload_dict and isinstance(payload_dict["metrics"], list):
            for metric in payload_dict["metrics"]:
                if not isinstance(metric, Mapping):
                    raise WorkspaceMcpError("invalid_measurement", "metric entry must be an object")
                _validate_measurement(metric)
        semantic = {
            "schema_version": RESEARCH_OBJECT_SCHEMA_VERSION,
            "object_id": object_id,
            "kind": kind.value,
            "revision": revision,
            "parent_revision_digest": parent_revision_digest,
            "state": state,
            "visibility": visibility.to_wire(),
            "payload": payload_dict,
            "provenance": dict(provenance),
        }
        return cls(
            object_id=object_id,
            kind=kind,
            revision=revision,
            parent_revision_digest=parent_revision_digest,
            state=state,
            verdict=verdict,
            certainty=certainty,
            visibility=visibility,
            payload=payload_dict,
            provenance=dict(provenance),
            content_digest_sha256=canonical_sha256_hex(semantic),
            telemetry=dict(telemetry or {}),
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ResearchObjectEnvelope:
        if not isinstance(raw, Mapping):
            raise WorkspaceMcpError("invalid_envelope", "research object envelope must be an object")
        allowed = {
            "schema_version",
            "object_id",
            "kind",
            "revision",
            "parent_revision_digest",
            "state",
            "verdict",
            "certainty",
            "visibility",
            "payload",
            "provenance",
            "content_digest_sha256",
            "telemetry",
        }
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise WorkspaceMcpError("unknown_fields", f"unknown research object fields: {', '.join(unknown)}")
        if raw.get("schema_version") != RESEARCH_OBJECT_SCHEMA_VERSION:
            raise WorkspaceMcpError(
                "invalid_schema_version",
                f"expected schema_version {RESEARCH_OBJECT_SCHEMA_VERSION!r}, got {raw.get('schema_version')!r}",
            )
        kind_raw = raw.get("kind")
        if not isinstance(kind_raw, str):
            raise WorkspaceMcpError("invalid_id", "kind must be a string")
        try:
            kind = ResearchObjectKind(kind_raw)
        except ValueError as exc:
            raise WorkspaceMcpError("invalid_id", f"unknown research object kind {kind_raw!r}") from exc
        state = raw.get("state")
        if not isinstance(state, str) or not state.strip():
            raise WorkspaceMcpError("invalid_envelope", "state must be a non-empty string")
        payload_obj = raw.get("payload")
        provenance_obj = raw.get("provenance")
        if not isinstance(payload_obj, Mapping) or not isinstance(provenance_obj, Mapping):
            raise WorkspaceMcpError("invalid_envelope", "payload and provenance must be objects")
        visibility = VisibilityPolicy.from_dict(raw.get("visibility"))  # type: ignore[arg-type]
        verdict_raw = raw.get("verdict")
        verdict = None if verdict_raw is None else parse_evidence_relation(verdict_raw)
        certainty_raw = raw.get("certainty")
        certainty = EpistemicCertainty.PENDING if certainty_raw is None else EpistemicCertainty(str(certainty_raw))
        telemetry_raw = raw.get("telemetry")
        if telemetry_raw is not None and not isinstance(telemetry_raw, Mapping):
            raise WorkspaceMcpError("invalid_envelope", "telemetry must be an object")
        env = cls.create(
            object_id=str(raw.get("object_id") or ""),
            kind=kind,
            revision=raw.get("revision"),  # type: ignore[arg-type]
            parent_revision_digest=raw.get("parent_revision_digest"),
            state=state,
            visibility=visibility,
            payload=payload_obj,
            provenance=provenance_obj,
            verdict=verdict,
            certainty=certainty,
            telemetry=telemetry_raw,
        )
        declared_digest = raw.get("content_digest_sha256")
        if declared_digest is not None and (
            not isinstance(declared_digest, str) or declared_digest != env.content_digest_sha256
        ):
            raise WorkspaceMcpError(
                "digest_mismatch",
                f"declared content_digest_sha256 {declared_digest!r} != computed {env.content_digest_sha256!r}",
            )
        return env

    @classmethod
    def from_json(cls, raw_json: str | bytes) -> ResearchObjectEnvelope:
        parsed = loads_strict_json(raw_json, field="research_object")
        return cls.from_dict(parsed)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": RESEARCH_OBJECT_SCHEMA_VERSION,
            "object_id": self.object_id,
            "kind": self.kind.value,
            "revision": self.revision,
            "parent_revision_digest": self.parent_revision_digest,
            "state": self.state,
            "visibility": self.visibility.to_wire(),
            "payload": self.payload,
            "provenance": self.provenance,
            "content_digest_sha256": self.content_digest_sha256,
        }

    def to_canonical_json(self) -> str:
        return canonical_json_str(self.to_canonical_dict())

    def to_wire(self) -> dict[str, Any]:
        return {
            **self.to_canonical_dict(),
            "verdict": None if self.verdict is None else self.verdict.value,
            "certainty": self.certainty.value,
            "telemetry": self.telemetry,
        }


@dataclass(frozen=True, slots=True)
class NotebookBlockProjection:
    block_id: str
    title: str
    revision: int
    body_markdown: str
    visibility: VisibilityPolicy
    content_digest_sha256: str

    @classmethod
    def create(
        cls,
        *,
        block_id: str,
        title: str,
        revision: int,
        body_markdown: str,
        visibility: VisibilityPolicy,
    ) -> NotebookBlockProjection:
        clean_body, _ = redact(body_markdown)
        digest = canonical_sha256_hex({"block_id": block_id, "title": title, "revision": revision, "body_markdown": clean_body})
        return cls(
            block_id=block_id,
            title=title,
            revision=revision,
            body_markdown=clean_body,
            visibility=visibility,
            content_digest_sha256=digest,
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "title": self.title,
            "revision": self.revision,
            "body_markdown": self.body_markdown,
            "visibility": self.visibility.to_wire(),
            "content_digest_sha256": self.content_digest_sha256,
        }


@dataclass(frozen=True, slots=True)
class ProofReceiptEvidence:
    """Detached ADR-002 evidence for a specific receipt, outside its signed body."""

    receipt_digest_sha256: str
    source_digest_sha256: str
    signature_alg: str
    signature_hex: str
    offline_verifiable: bool
    proof_uri: str
    provenance: Mapping[str, Any] = field(hash=False)
    verification_cost: Mapping[str, Any] = field(hash=False)
    mathlib_rev: str | None = None
    claim_ref: SynthEntityRef | None = None


@dataclass(frozen=True, slots=True)
class ProofReceiptProjection:
    proof_ref: SynthEntityRef
    theorem_name: str
    verifier_kind: str
    statement_sha256: str
    checker_version: str
    verdict: EpistemicVerdict
    certainty: EpistemicCertainty
    job_ref: SynthEntityRef
    visibility: VisibilityPolicy
    receipt_digest_sha256: str
    remote_lane: str | None = None
    evidence: ProofReceiptEvidence | None = None

    def __post_init__(self) -> None:
        if self.remote_lane is not None:
            _validate_remote_lane(self.remote_lane)
        if self.evidence is not None and (
            not isinstance(self.evidence, ProofReceiptEvidence)
            or self.evidence.receipt_digest_sha256 != self.receipt_digest_sha256
        ):
            raise WorkspaceMcpError("invalid_proof_receipt", "evidence belongs to another receipt")
        body = self.to_wire()
        del body["visibility"], body["receipt_digest_sha256"]
        if canonical_sha256_hex(body) != self.receipt_digest_sha256:
            raise WorkspaceMcpError("invalid_proof_receipt", "receipt digest does not bind remote_lane")

    @classmethod
    def create(
        cls, *, proof_ref: SynthEntityRef, theorem_name: str, verifier_kind: str,
        statement_sha256: str, checker_version: str, verdict: EpistemicVerdict,
        certainty: EpistemicCertainty, job_ref: SynthEntityRef, visibility: VisibilityPolicy,
        remote_lane: str | None = None, evidence: ProofReceiptEvidence | None = None,
    ) -> ProofReceiptProjection:
        if proof_ref.kind != ResearchObjectKind.PROOF.value:
            raise WorkspaceMcpError("invalid_proof_receipt", "proof_ref must have kind='proof'")
        if job_ref.kind not in {ResearchObjectKind.JOB.value, "public_run", "cloud_run"}:
            raise WorkspaceMcpError("invalid_proof_receipt", "job_ref must have kind='job' or 'public_run'")
        if not _SHA256_HEX_RE.fullmatch(statement_sha256):
            raise WorkspaceMcpError("invalid_proof_receipt", "statement_sha256 must be 64 lowercase hex chars")
        body: dict[str, Any] = {
            "proof_ref": proof_ref.to_wire(),
            "theorem_name": theorem_name,
            "verifier_kind": verifier_kind,
            "statement_sha256": statement_sha256,
            "checker_version": checker_version,
            "verdict": verdict.value,
            "certainty": certainty.value,
            "job_ref": job_ref.to_wire(),
        }
        if remote_lane is not None:
            _validate_remote_lane(remote_lane)
            body["remote_lane"] = remote_lane
        return cls(
            proof_ref=proof_ref, theorem_name=theorem_name, verifier_kind=verifier_kind,
            statement_sha256=statement_sha256, checker_version=checker_version, verdict=verdict,
            certainty=certainty, job_ref=job_ref, visibility=visibility, remote_lane=remote_lane,
            receipt_digest_sha256=canonical_sha256_hex(body), evidence=evidence,
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "proof_ref": self.proof_ref.to_wire(),
            "theorem_name": self.theorem_name,
            "verifier_kind": self.verifier_kind,
            "statement_sha256": self.statement_sha256,
            "checker_version": self.checker_version,
            "verdict": self.verdict.value,
            "certainty": self.certainty.value,
            "job_ref": self.job_ref.to_wire(),
            "visibility": self.visibility.to_wire(),
            "receipt_digest_sha256": self.receipt_digest_sha256,
            **({"remote_lane": self.remote_lane} if self.remote_lane is not None else {}),
        }


def _validate_remote_lane(lane: object) -> None:
    if not isinstance(lane, str) or lane not in mcp_flow_lanes.REMOTE_LANES:
        raise WorkspaceMcpError("unsupported_remote_lane", "unsupported proof receipt remote_lane")


_CONFORMANCE_EXPORTS: Final = frozenset({
    "DECISION_BRIDGE_SCHEMA_VERSION", "JOB_RUN_BINDING_SCHEMA_VERSION",
    "CostMeasurement", "DecisionBridge", "EvidenceBinding", "JobRunBinding", "MetricMeasurement", "SupervisionInput",
})


def __getattr__(name: str) -> Any:
    if name in _CONFORMANCE_EXPORTS:
        from . import mcp_ontology_conformance

        return getattr(mcp_ontology_conformance, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
