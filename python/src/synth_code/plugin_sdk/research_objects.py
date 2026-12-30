"""Revisioned, content-addressed research objects."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from ._research_inputs import (
    AttributionEntry,
    ExperimentPayload,
    IdeaPayload,
    MetricMeasurement,
    QuestionPayload,
    SourcePayload,
)
from ._research_outputs import (
    ContributionPayload,
    DecisionPayload,
    JobPayload,
    ProofPayload,
    ResearchNotePayload,
    ResultPayload,
)
from ._research_states import (
    _STATE_ENUM_BY_KIND,
    ALLOWED_TRANSITIONS,
    ContributionState,
    DecisionState,
    DecisionVerdict,
    EvidenceTier,
    ExperimentState,
    IdeaState,
    JobCleanupStatus,
    JobExecutionStatus,
    MetricState,
    NoteKind,
    ProofState,
    QuestionState,
    ResearchNoteState,
    ResultState,
    SourceKind,
    SourceState,
)
from ._research_wire import (
    _VISIBILITY_RANK,
    ALLOWED_CAPABILITIES,
    KIND_PREFIX,
    LIMITS,
    PLUGIN_EVENT_SCHEMA_VERSION,
    RESEARCH_OBJECT_SCHEMA_VERSION,
    AuthorKind,
    ContractError,
    ContractErrorCode,
    ObjectRef,
    Provenance,
    RedactionTier,
    ResearchObjectKind,
    VisibilityPolicy,
    VisibilityScope,
    _req_enum,
    _req_int,
    _req_sha256,
    _req_str,
    _require,
    canonical_json_bytes,
    check_exact_keys,
    loads_strict_json,
    new_object_id,
    sha256_canonical,
    to_plain_dict,
    validate_object_id,
)

__all__ = (
    "ALLOWED_CAPABILITIES",
    "ALLOWED_TRANSITIONS",
    "KIND_PREFIX",
    "LIMITS",
    "PLUGIN_EVENT_SCHEMA_VERSION",
    "RESEARCH_OBJECT_SCHEMA_VERSION",
    "AttributionEntry",
    "AuthorKind",
    "ContractError",
    "ContractErrorCode",
    "ContributionPayload",
    "ContributionState",
    "DecisionPayload",
    "DecisionState",
    "DecisionVerdict",
    "EvidenceTier",
    "ExperimentPayload",
    "ExperimentState",
    "IdeaPayload",
    "IdeaState",
    "JobCleanupStatus",
    "JobExecutionStatus",
    "JobPayload",
    "MetricMeasurement",
    "MetricState",
    "NoteKind",
    "ObjectRef",
    "ProofPayload",
    "ProofState",
    "Provenance",
    "QuestionPayload",
    "QuestionState",
    "RedactionTier",
    "ResearchNotePayload",
    "ResearchNoteState",
    "ResearchObject",
    "ResearchObjectKind",
    "ResearchObjectPayload",
    "ResultPayload",
    "ResultState",
    "SourceKind",
    "SourcePayload",
    "SourceState",
    "VisibilityPolicy",
    "VisibilityScope",
    "canonical_json_bytes",
    "check_exact_keys",
    "loads_strict_json",
    "new_object_id",
    "sha256_canonical",
    "to_plain_dict",
    "validate_object_id",
)

ResearchObjectPayload = (
    QuestionPayload
    | IdeaPayload
    | SourcePayload
    | ExperimentPayload
    | ResultPayload
    | ProofPayload
    | JobPayload
    | DecisionPayload
    | ResearchNotePayload
    | ContributionPayload
)
_PAYLOAD_TYPE_BY_KIND: Mapping[ResearchObjectKind, type[Any]] = MappingProxyType(
    {
        ResearchObjectKind.QUESTION: QuestionPayload,
        ResearchObjectKind.IDEA: IdeaPayload,
        ResearchObjectKind.SOURCE: SourcePayload,
        ResearchObjectKind.EXPERIMENT: ExperimentPayload,
        ResearchObjectKind.RESULT: ResultPayload,
        ResearchObjectKind.PROOF: ProofPayload,
        ResearchObjectKind.JOB: JobPayload,
        ResearchObjectKind.DECISION: DecisionPayload,
        ResearchObjectKind.RESEARCH_NOTE: ResearchNotePayload,
        ResearchObjectKind.CONTRIBUTION: ContributionPayload,
    }
)


@dataclass(frozen=True, slots=True)
class ResearchObject:
    """Canonical revisioned Research Object envelope shared by all 11 first-party plugins."""

    schema_version: str
    object_id: str
    kind: ResearchObjectKind
    revision: int
    parent_revision_digest: str | None
    state: str
    provenance: Provenance
    visibility: VisibilityPolicy
    payload: ResearchObjectPayload
    content_digest_sha256: str
    telemetry: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _require(
            self.schema_version == RESEARCH_OBJECT_SCHEMA_VERSION,
            ContractErrorCode.SCHEMA_VERSION_MISMATCH,
            "schema_version",
            f"expected {RESEARCH_OBJECT_SCHEMA_VERSION!r}",
        )
        validate_object_id(self.object_id, expected_kind=self.kind, field="object_id")
        _req_int(self.revision, "revision", low=1, high=1_000_000)
        if self.revision == 1:
            _require(
                self.parent_revision_digest is None,
                ContractErrorCode.REVISION_CONFLICT,
                "parent_revision_digest",
                "revision 1 must have parent_revision_digest=None",
            )
        else:
            _req_sha256(self.parent_revision_digest, "parent_revision_digest")
        _req_enum(_STATE_ENUM_BY_KIND[self.kind], self.state, "state")
        expected_type = _PAYLOAD_TYPE_BY_KIND[self.kind]
        _require(
            isinstance(self.payload, expected_type),
            ContractErrorCode.INVALID_FIELD,
            "payload",
            f"kind {self.kind.value} requires {expected_type.__name__}",
        )
        _req_sha256(self.content_digest_sha256, "content_digest_sha256")
        expected_digest = sha256_canonical(self._semantic_dict(), field="research_object")
        _require(
            self.content_digest_sha256 == expected_digest,
            ContractErrorCode.DIGEST_MISMATCH,
            "content_digest_sha256",
            "content digest mismatch",
        )
        if self.telemetry is not None:
            canonical_json_bytes(self.telemetry, field="telemetry", max_bytes=8_192)

    def _semantic_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "object_id": self.object_id,
            "kind": self.kind.value,
            "revision": self.revision,
            "parent_revision_digest": self.parent_revision_digest,
            "state": self.state,
            "provenance": self.provenance.to_dict(),
            "visibility": self.visibility.to_dict(),
            "payload": self.payload.to_dict(),
        }

    @classmethod
    def create(
        cls,
        *,
        kind: ResearchObjectKind,
        state: StrEnum | str,
        provenance: Provenance,
        visibility: VisibilityPolicy,
        payload: ResearchObjectPayload,
        object_id: str | None = None,
        telemetry: Mapping[str, Any] | None = None,
    ) -> ResearchObject:
        resolved_id = new_object_id(kind) if object_id is None else object_id
        resolved_state = _req_enum(
            _STATE_ENUM_BY_KIND[kind], state.value if isinstance(state, StrEnum) else state, "state"
        ).value
        semantic = {
            "schema_version": RESEARCH_OBJECT_SCHEMA_VERSION,
            "object_id": resolved_id,
            "kind": kind.value,
            "revision": 1,
            "parent_revision_digest": None,
            "state": resolved_state,
            "provenance": provenance.to_dict(),
            "visibility": visibility.to_dict(),
            "payload": payload.to_dict(),
        }
        return cls(
            RESEARCH_OBJECT_SCHEMA_VERSION,
            resolved_id,
            kind,
            1,
            None,
            resolved_state,
            provenance,
            visibility,
            payload,
            sha256_canonical(semantic, field="research_object"),
            None if telemetry is None else MappingProxyType(dict(telemetry)),
        )

    def revise(
        self,
        *,
        provenance: Provenance,
        state: StrEnum | str | None = None,
        payload: ResearchObjectPayload | None = None,
        visibility: VisibilityPolicy | None = None,
        explicit_visibility_promotion: bool = False,
        telemetry: Mapping[str, Any] | None = None,
    ) -> ResearchObject:
        next_state = (
            self.state
            if state is None
            else _req_enum(
                _STATE_ENUM_BY_KIND[self.kind], state.value if isinstance(state, StrEnum) else state, "state"
            ).value
        )
        _require(
            next_state in ALLOWED_TRANSITIONS[self.kind][self.state],
            ContractErrorCode.INVALID_TRANSITION,
            "state",
            f"disallowed {self.kind.value} transition {self.state!r} -> {next_state!r}",
        )
        next_vis = self.visibility if visibility is None else visibility
        prior = self.visibility
        _require(
            next_vis.owner_profile_id == prior.owner_profile_id and next_vis.workspace_id == prior.workspace_id,
            ContractErrorCode.VISIBILITY_ESCALATION_DENIED,
            "visibility",
            "owner and workspace cannot change on revision",
        )
        if (
            _VISIBILITY_RANK[next_vis.visibility] > _VISIBILITY_RANK[prior.visibility]
            or not set(prior.required_capabilities).issubset(next_vis.required_capabilities)
            or not set(next_vis.allowed_profiles).issubset(prior.allowed_profiles)
            or next_vis.redaction_tier != prior.redaction_tier
        ):
            _require(
                explicit_visibility_promotion is True,
                ContractErrorCode.VISIBILITY_ESCALATION_DENIED,
                "visibility",
                f"widening {self.visibility.visibility.value} -> {next_vis.visibility.value} requires explicit promotion",
            )
        next_payload = self.payload if payload is None else payload
        semantic = {
            "schema_version": RESEARCH_OBJECT_SCHEMA_VERSION,
            "object_id": self.object_id,
            "kind": self.kind.value,
            "revision": self.revision + 1,
            "parent_revision_digest": self.content_digest_sha256,
            "state": next_state,
            "provenance": provenance.to_dict(),
            "visibility": next_vis.to_dict(),
            "payload": next_payload.to_dict(),
        }
        return ResearchObject(
            RESEARCH_OBJECT_SCHEMA_VERSION,
            self.object_id,
            self.kind,
            self.revision + 1,
            self.content_digest_sha256,
            next_state,
            provenance,
            next_vis,
            next_payload,
            sha256_canonical(semantic, field="research_object"),
            None if telemetry is None else MappingProxyType(dict(telemetry)),
        )

    def to_ref(self) -> ObjectRef:
        return ObjectRef(self.object_id, self.kind, self.revision, self.content_digest_sha256)

    def lifecycle_event_type(self, verb: str) -> str:
        _require(
            verb in ("created", "revised", "state_changed"),
            ContractErrorCode.INVALID_FIELD,
            "verb",
            "expected created|revised|state_changed",
        )
        short = "note" if self.kind is ResearchObjectKind.RESEARCH_NOTE else self.kind.value
        return f"research.{short}.{verb}"

    def to_dict(self) -> dict[str, Any]:
        out = self._semantic_dict()
        out["content_digest_sha256"] = self.content_digest_sha256
        if self.telemetry is not None:
            out["telemetry"] = dict(self.telemetry)
        return out

    def to_canonical_json(self) -> str:
        return canonical_json_bytes(self.to_dict(), field="research_object").decode("utf-8")

    @classmethod
    def from_dict(cls, raw: object) -> ResearchObject:
        d = check_exact_keys(
            raw,
            frozenset(
                {
                    "schema_version",
                    "object_id",
                    "kind",
                    "revision",
                    "parent_revision_digest",
                    "state",
                    "provenance",
                    "visibility",
                    "payload",
                    "content_digest_sha256",
                }
            ),
            "research_object",
            optional=frozenset({"telemetry"}),
        )
        kind = _req_enum(ResearchObjectKind, d["kind"], "research_object.kind")
        telem = d.get("telemetry")
        if telem is not None:
            _require(
                isinstance(telem, dict),
                ContractErrorCode.INVALID_FIELD,
                "research_object.telemetry",
                "expected dict or None",
            )
        return cls(
            _req_str(d["schema_version"], "research_object.schema_version", max_len=64),
            _req_str(d["object_id"], "research_object.object_id", max_len=64),
            kind,
            _req_int(d["revision"], "research_object.revision", low=1, high=1_000_000),
            None
            if d["parent_revision_digest"] is None
            else _req_sha256(d["parent_revision_digest"], "research_object.parent_revision_digest"),
            _req_str(d["state"], "research_object.state", max_len=64),
            Provenance.from_dict(d["provenance"], "research_object.provenance"),
            VisibilityPolicy.from_dict(d["visibility"], "research_object.visibility"),
            _PAYLOAD_TYPE_BY_KIND[kind].from_dict(d["payload"]),
            _req_sha256(d["content_digest_sha256"], "research_object.content_digest_sha256"),
            None if telem is None else MappingProxyType(dict(telem)),
        )

    @classmethod
    def from_json(cls, raw: str | bytes) -> ResearchObject:
        return cls.from_dict(loads_strict_json(raw, field="research_object", max_bytes=LIMITS.max_object_bytes))
